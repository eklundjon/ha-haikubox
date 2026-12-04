"""Tests for AudioCache: clip ids, URL resolution, fetching and encoding,
pruning, ffmpeg warning."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.haikubox.audio_cache import AudioCache
from custom_components.haikubox.const import CACHE_URL_BASE

SERIAL = "100000003d7c9f2b"
_MARKER = "ffmpeg is unavailable"


def _fresh_dir(directory: Path) -> Path:
    # The test config dir persists across tests/runs — start each prune test
    # from a clean cache directory.
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _write_clip(directory: Path, name: str, age_days: float = 0) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.flac"
    path.write_bytes(b"clip")
    if age_days:
        old = time.time() - age_days * 86400
        os.utime(path, (old, old))
    return path


async def test_async_init_warns_when_ffmpeg_missing(
    hass: HomeAssistant, caplog
) -> None:
    cache = AudioCache(hass, None, SERIAL, ffmpeg_bin=None)
    with caplog.at_level(logging.WARNING):
        await cache.async_init()
    assert _MARKER in caplog.text


async def test_async_init_silent_when_ffmpeg_present(
    hass: HomeAssistant, caplog
) -> None:
    cache = AudioCache(hass, None, SERIAL, ffmpeg_bin="/usr/bin/ffmpeg")
    with caplog.at_level(logging.WARNING):
        await cache.async_init()
    assert _MARKER not in caplog.text


def test_clip_id_is_stable_across_signed_urls() -> None:
    base = "https://s3.amazonaws.com/box/clip.flac"
    a = AudioCache.clip_id(f"{base}?sig=AAA&exp=1")
    b = AudioCache.clip_id(f"{base}?sig=BBB&exp=2")
    # Keyed on the object path, not the (rotating) query/signature.
    assert a == b
    assert len(a) == 16


def test_clip_id_none_for_missing_url() -> None:
    assert AudioCache.clip_id(None) is None
    assert AudioCache.clip_id("") is None


def test_url_for_only_when_cached(hass: HomeAssistant) -> None:
    cache = AudioCache(hass, None, SERIAL)
    wav = "https://s3.amazonaws.com/box/clip.flac?sig=x"
    assert cache.url_for(wav) is None  # not cached yet
    cid = AudioCache.clip_id(wav)
    cache._cached[cid] = "m4a"
    assert cache.url_for(wav) == f"{CACHE_URL_BASE}/audio/{SERIAL}/{cid}.m4a"
    cache._cached[cid] = "flac"  # raw clip (no ffmpeg) or one from an older version
    assert cache.url_for(wav) == f"{CACHE_URL_BASE}/audio/{SERIAL}/{cid}.flac"


async def test_prune_drops_clips_older_than_window(hass: HomeAssistant) -> None:
    # Distinct serial per prune test: the cache dir is keyed by serial, and the
    # test config dir can persist files between tests.
    cache = AudioCache(hass, None, "aaaaaaaaaaaaaaa1")
    _fresh_dir(cache._dir)
    _write_clip(cache._dir, "fresh", age_days=1)
    _write_clip(cache._dir, "stale", age_days=40)

    await cache.async_prune(max_age_days=30, max_bytes=10_000)

    remaining = {p.stem for p in cache._dir.glob("*.flac")}
    assert remaining == {"fresh"}


async def test_prune_trims_to_size_cap_oldest_first(hass: HomeAssistant) -> None:
    cache = AudioCache(hass, None, "aaaaaaaaaaaaaaa2")
    _fresh_dir(cache._dir)
    # all within the age window, but over the cap; ages give a clear order
    for i in range(5):
        _write_clip(cache._dir, f"clip{i}", age_days=i)  # clip0 newest … clip4 oldest
    (cache._dir / "clip0.flac").rename(cache._dir / "clip0.m4a")  # both kinds count

    # Each clip is 4 bytes, so 12 bytes keeps three.
    await cache.async_prune(max_age_days=365, max_bytes=12)

    remaining = {p.name for p in cache._dir.iterdir()}
    assert remaining == {"clip0.m4a", "clip1.flac", "clip2.flac"}  # the 3 newest survive


async def test_prune_waits_for_conversion_before_size_cap(hass: HomeAssistant) -> None:
    cache = AudioCache(hass, None, "aaaaaaaaaaaaaaa4")
    _fresh_dir(cache._dir)
    for i in range(3):
        _write_clip(cache._dir, f"clip{i}", age_days=i)
    _write_clip(cache._dir, "stale", age_days=40)
    cache._converting = True

    await cache.async_prune(max_age_days=30, max_bytes=4)

    # The age limit still applies; the size cap waits for the conversion.
    assert {p.stem for p in cache._dir.iterdir()} == {"clip0", "clip1", "clip2"}


async def test_index_prefers_aac_and_drops_leftovers(hass: HomeAssistant) -> None:
    cache = AudioCache(hass, None, "aaaaaaaaaaaaaaa3")
    _fresh_dir(cache._dir)
    for name in ("both.flac", "both.m4a", "old.flac", "new.m4a", "x.src.flac", "x.tmp.m4a"):
        (cache._dir / name).write_bytes(b"clip")

    await cache.async_init()

    assert cache._cached == {"both": "m4a", "old": "flac", "new": "m4a"}
    # An interrupted download or encode is never served, so it goes, and so does
    # a FLAC already converted (its delete interrupted by a restart).
    assert {p.name for p in cache._dir.iterdir()} == {"both.m4a", "old.flac", "new.m4a"}


# ---- fetching and encoding -------------------------------------------------- #

_WAV = "https://s3.amazonaws.com/box/clip.flac?sig=x"


class _Resp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Session:
    def __init__(self, body: bytes = b"raw-flac", status: int = 200) -> None:
        self.body, self.status, self.calls = body, status, 0

    def get(self, url: str) -> _Resp:
        self.calls += 1
        return _Resp(self.status, self.body)


def _cache(hass: HomeAssistant, serial: str, *, ffmpeg: str | None, peak: float | None,
           encode_ok: bool = True) -> tuple[AudioCache, list[tuple[str, ...]], _Session]:
    """An AudioCache whose ffmpeg calls are faked: peak is what volumedetect
    reports, and the encode writes a stand-in AAC file unless encode_ok is False."""
    session = _Session()
    cache = AudioCache(hass, session, serial, ffmpeg_bin=ffmpeg, norm_target_db=-3)
    _fresh_dir(cache._dir)
    runs: list[tuple[str, ...]] = []

    async def measure(path: Path) -> float | None:
        return peak

    async def run(*args: str) -> int:
        runs.append(args)
        if not encode_ok:
            return 1
        Path(args[-1]).write_bytes(b"aac")
        return 0

    cache._measure_peak = measure
    cache._run_ffmpeg = run
    return cache, runs, session


async def test_fetch_normalizes_and_stores_aac(hass: HomeAssistant) -> None:
    cache, runs, _ = _cache(hass, "aaaaaaaaaaaaaab1", ffmpeg="ffmpeg", peak=-40.0)
    cid = AudioCache.clip_id(_WAV)

    url = await cache.async_fetch(_WAV)

    assert url == f"{CACHE_URL_BASE}/audio/aaaaaaaaaaaaaab1/{cid}.m4a"
    assert {p.name for p in cache._dir.iterdir()} == {f"{cid}.m4a"}
    (args,) = runs
    assert "volume=37.0dB" in args  # -3 target minus the -40 peak
    assert args[args.index("-c:a") + 1] == "aac"


async def test_fetch_caps_the_gain(hass: HomeAssistant) -> None:
    cache, runs, _ = _cache(hass, "aaaaaaaaaaaaaab2", ffmpeg="ffmpeg", peak=-58.0)
    await cache.async_fetch(_WAV)
    assert "volume=50.0dB" in runs[0]


async def test_fetch_keeps_raw_flac_when_encoding_fails(hass: HomeAssistant) -> None:
    cache, _, _ = _cache(
        hass, "aaaaaaaaaaaaaab3", ffmpeg="ffmpeg", peak=-40.0, encode_ok=False
    )
    cid = AudioCache.clip_id(_WAV)

    url = await cache.async_fetch(_WAV)

    assert url == f"{CACHE_URL_BASE}/audio/aaaaaaaaaaaaaab3/{cid}.flac"
    assert {p.name for p in cache._dir.iterdir()} == {f"{cid}.flac"}
    assert (cache._dir / f"{cid}.flac").read_bytes() == b"raw-flac"


async def test_fetch_keeps_raw_flac_without_ffmpeg(hass: HomeAssistant) -> None:
    cache, runs, _ = _cache(hass, "aaaaaaaaaaaaaab4", ffmpeg=None, peak=None)
    cid = AudioCache.clip_id(_WAV)

    assert (await cache.async_fetch(_WAV)).endswith(f"/{cid}.flac")
    assert runs == []


async def test_fetch_drops_silent_clip_and_remembers(hass: HomeAssistant) -> None:
    cache, runs, session = _cache(hass, "aaaaaaaaaaaaaab5", ffmpeg="ffmpeg", peak=-68.0)

    assert await cache.async_fetch(_WAV) is None
    assert await cache.async_fetch(_WAV) is None
    assert list(cache._dir.iterdir()) == []
    assert runs == []
    assert session.calls == 1  # not downloaded again


async def test_fetch_cached_clip_skips_download(hass: HomeAssistant) -> None:
    cache, _, session = _cache(hass, "aaaaaaaaaaaaaab6", ffmpeg="ffmpeg", peak=-40.0)
    first = await cache.async_fetch(_WAV)
    assert await cache.async_fetch(_WAV) == first
    assert session.calls == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_real_ffmpeg_encodes_quiet_clip_to_small_aac(hass: HomeAssistant) -> None:
    """End to end with the real binary: a quiet 3 s FLAC comes out as AAC, louder."""
    ffmpeg = shutil.which("ffmpeg")
    src_dir = _fresh_dir(Path(hass.config.path("ffmpeg_src")))
    raw = src_dir / "quiet.flac"
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=3000:duration=3:sample_rate=48000",
        "-f", "lavfi", "-i", "anoisesrc=amplitude=0.002:duration=3:sample_rate=48000",
        "-filter_complex", "[0][1]amix=inputs=2,volume=-25dB", "-c:a", "flac", str(raw),
    )
    assert await proc.wait() == 0
    session = _Session(body=raw.read_bytes())
    cache = AudioCache(hass, session, "aaaaaaaaaaaaaab7", ffmpeg_bin=ffmpeg)
    _fresh_dir(cache._dir)

    url = await cache.async_fetch(_WAV)

    assert url is not None and url.endswith(".m4a")
    out = cache._dir / Path(url).name
    assert out.read_bytes()[4:8] == b"ftyp"  # an MP4 container
    peak = await cache._measure_peak(out)
    assert peak is not None and peak > -10  # normalized toward the -3 dB target
    assert out.stat().st_size < raw.stat().st_size * 2



# ---- converting older FLAC clips --------------------------------------------- #


async def _legacy_cache(hass: HomeAssistant, serial: str, **kw: Any) -> tuple[AudioCache, list]:
    cache, runs, _ = _cache(hass, serial, **kw)
    _write_clip(cache._dir, "aaaa", age_days=10)
    _write_clip(cache._dir, "bbbb", age_days=20)
    (cache._dir / "cccc.m4a").write_bytes(b"aac")
    await cache.async_init()
    return cache, runs


async def test_convert_legacy_reencodes_flac_keeping_age(hass: HomeAssistant) -> None:
    cache, runs = await _legacy_cache(hass, "aaaaaaaaaaaaaac1", ffmpeg="ffmpeg", peak=-3.0)
    mtime = (cache._dir / "bbbb.flac").stat().st_mtime

    assert await cache.async_convert_legacy(pause=0) == 2

    assert {p.name for p in cache._dir.iterdir()} == {"aaaa.m4a", "bbbb.m4a", "cccc.m4a"}
    assert cache._cached == {"aaaa": "m4a", "bbbb": "m4a", "cccc": "m4a"}
    assert (cache._dir / "bbbb.m4a").stat().st_mtime == pytest.approx(mtime)
    assert len(runs) == 2  # the AAC clip isn't touched
    assert all("volume=0.0dB" in r for r in runs)  # already normalized
    assert cache._converting is False


async def test_convert_legacy_leaves_flac_when_encoding_fails(hass: HomeAssistant) -> None:
    cache, _ = await _legacy_cache(
        hass, "aaaaaaaaaaaaaac2", ffmpeg="ffmpeg", peak=-3.0, encode_ok=False
    )
    assert await cache.async_convert_legacy(pause=0) == 0
    assert {p.name for p in cache._dir.iterdir()} == {"aaaa.flac", "bbbb.flac", "cccc.m4a"}
    assert cache._cached["aaaa"] == "flac"


async def test_convert_legacy_needs_ffmpeg(hass: HomeAssistant) -> None:
    cache, runs = await _legacy_cache(hass, "aaaaaaaaaaaaaac3", ffmpeg=None, peak=None)
    await cache.async_convert_legacy(pause=0)
    assert runs == []
    assert (cache._dir / "aaaa.flac").exists()


async def test_convert_legacy_skips_silent_clip(hass: HomeAssistant) -> None:
    cache, runs = await _legacy_cache(hass, "aaaaaaaaaaaaaac4", ffmpeg="ffmpeg", peak=-70.0)
    await cache.async_convert_legacy(pause=0)
    assert runs == []
    assert (cache._dir / "aaaa.flac").exists()
