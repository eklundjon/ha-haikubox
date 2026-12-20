"""Tests for AudioCache: clip ids, URL resolution, fetching and encoding,
pruning, ffmpeg warning."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.haikubox import audio_cache
from custom_components.haikubox.audio_cache import AudioCache
from custom_components.haikubox.const import CACHE_URL_BASE

from .http_fakes import FakeResponse as _Resp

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


def test_clip_id_offset_zero_matches_plain_url() -> None:
    # 3 s clips (offset 0, no fragment) keep the ids older versions gave them.
    base = "https://s3.amazonaws.com/box/clip.flac?sig=A"
    assert AudioCache.clip_id(f"{base}#t=0") == AudioCache.clip_id(base)
    assert AudioCache.clip_id(f"{base}#t=junk") == AudioCache.clip_id(base)


def test_clip_id_separates_detections_sharing_a_file() -> None:
    base = "https://s3.us-east-005.backblazeb2.com/b/box_1797544670.flac"
    a = AudioCache.clip_id(f"{base}?sig=A#t=25.25")
    b = AudioCache.clip_id(f"{base}?sig=A#t=26.5")
    assert len({a, b, AudioCache.clip_id(f"{base}?sig=A")}) == 3
    assert AudioCache.clip_id(f"{base}?sig=B#t=25.25") == a  # signature still ignored


def test_split_ref() -> None:
    url = "https://h/b/c.flac?X-Amz-Signature=abc"
    assert AudioCache.split_ref(f"{url}#t=14") == (url, 14.0)
    assert AudioCache.split_ref(f"{url}#t=2.75,5.75") == (url, 2.75)  # start,end form
    assert AudioCache.split_ref(url) == (url, 0.0)
    assert AudioCache.split_ref(f"{url}#t=-4") == (url, 0.0)
    assert AudioCache.split_ref(f"{url}#t=") == (url, 0.0)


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


class _ThreadCheckedIndex(dict):
    """A clip index that records which thread removes entries."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.deleted_on: list[str] = []

    def __delitem__(self, key: str) -> None:
        self.deleted_on.append(threading.current_thread().name)
        super().__delitem__(key)


async def test_prune_updates_the_index_on_the_event_loop(hass: HomeAssistant) -> None:
    """The files go on a worker thread, but the index changes on the event loop,
    where async_convert_legacy iterates it."""
    cache = AudioCache(hass, None, "aaaaaaaaaaaaaaa5")
    _fresh_dir(cache._dir)
    _write_clip(cache._dir, "fresh", age_days=1)
    _write_clip(cache._dir, "stale", age_days=40)
    cache._cached = _ThreadCheckedIndex({"fresh": "flac", "stale": "flac"})

    await cache.async_prune(max_age_days=30, max_bytes=10_000)

    assert dict(cache._cached) == {"fresh": "flac"}
    assert cache._cached.deleted_on == [threading.current_thread().name]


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


class _Session:
    def __init__(self, body: bytes = b"raw-flac", status: int = 200) -> None:
        self.body, self.status, self.calls = body, status, 0
        self.urls: list[str] = []

    def get(self, url: str) -> _Resp:
        self.calls += 1
        self.urls.append(url)
        return _Resp(self.status, self.body)


def _cache(hass: HomeAssistant, serial: str, *, ffmpeg: str | None, peak: float | None,
           encode_ok: bool = True) -> tuple[AudioCache, list[tuple[str, ...]], _Session]:
    """An AudioCache whose ffmpeg calls are faked: peak is what volumedetect
    reports (the windows it was asked about go in cache.measured), and the encode
    writes a stand-in AAC file unless encode_ok is False."""
    session = _Session()
    cache = AudioCache(hass, session, serial, ffmpeg_bin=ffmpeg, norm_target_db=-3)
    _fresh_dir(cache._dir)
    runs: list[tuple[str, ...]] = []
    cache.measured = []

    async def measure(path: Path, window: list[str] | None = None) -> float | None:
        cache.measured.append(window)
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


@pytest.mark.parametrize("status", [403, 404, 500])
async def test_fetch_http_error_caches_nothing_and_retries(
    hass: HomeAssistant, status: int
) -> None:
    # An expired signed URL or a server blip: no file, no play button, and not
    # remembered as silent, so the next poll's fresh URL is fetched again.
    cache, runs, session = _cache(hass, "aaaaaaaaaaaaaac7", ffmpeg="ffmpeg", peak=-40.0)
    session.status = status

    assert await cache.async_fetch(_WAV) is None
    assert list(cache._dir.iterdir()) == []
    assert runs == []
    assert cache.url_for(_WAV) is None

    session.status = 200
    assert await cache.async_fetch(_WAV) is not None
    assert session.calls == 2


@pytest.mark.parametrize("ref", [None, "", "https://example.com"])
async def test_fetch_without_a_clip_reference_makes_no_request(
    hass: HomeAssistant, ref: str | None
) -> None:
    cache, _, session = _cache(hass, "aaaaaaaaaaaaaac8", ffmpeg="ffmpeg", peak=-40.0)
    assert await cache.async_fetch(ref) is None
    assert session.calls == 0


_SHARED = "https://s3.us-east-005.backblazeb2.com/b/box_1797571100.flac?X-Amz-Signature=x"


def _input_window(args: tuple[str, ...] | list[str]) -> tuple[str, str]:
    """The -ss/-t pair, which must come before -i to trim the input."""
    args = list(args)
    i = args.index("-i")
    assert args.index("-ss") < i and args.index("-t") < i
    return args[args.index("-ss") + 1], args[args.index("-t") + 1]


async def test_fetch_trims_to_the_detection_window(hass: HomeAssistant) -> None:
    cache, runs, session = _cache(hass, "aaaaaaaaaaaaaab8", ffmpeg="ffmpeg", peak=-40.0)

    assert await cache.async_fetch(f"{_SHARED}#t=14") is not None

    assert session.urls == [_SHARED]  # the fragment is never sent
    (args,) = runs
    assert _input_window(args) == ("13.000", "5.000")  # 1 s either side of 14-17
    (window,) = cache.measured
    assert _input_window([*window, "-i"]) == ("13.000", "5.000")  # peak over the same span


async def test_fetch_window_starts_no_earlier_than_zero(hass: HomeAssistant) -> None:
    cache, runs, _ = _cache(hass, "aaaaaaaaaaaaaab9", ffmpeg="ffmpeg", peak=-40.0)
    await cache.async_fetch(f"{_SHARED}#t=0.5")
    assert _input_window(runs[0]) == ("0.000", "4.500")
    # A 3 s clip at offset 0 keeps all of it.
    await cache.async_fetch(_WAV)
    assert _input_window(runs[1]) == ("0.000", "4.000")


async def test_fetch_caches_each_detection_in_a_shared_file(hass: HomeAssistant) -> None:
    cache, _, session = _cache(hass, "aaaaaaaaaaaaaaba", ffmpeg="ffmpeg", peak=-40.0)
    a = await cache.async_fetch(f"{_SHARED}#t=25.25")
    b = await cache.async_fetch(f"{_SHARED}#t=6.5")
    assert a != b
    assert len(list(cache._dir.glob("*.m4a"))) == 2
    assert session.calls == 2
    assert cache.url_for(f"{_SHARED}#t=6.5") == b


async def test_convert_legacy_does_not_trim(hass: HomeAssistant) -> None:
    # An older clip's offset is unknown, so it's re-encoded whole.
    cache, runs = await _legacy_cache(hass, "aaaaaaaaaaaaaac5", ffmpeg="ffmpeg", peak=-3.0)
    await cache.async_convert_legacy(pause=0)
    assert runs and all("-ss" not in r for r in runs)
    assert cache.measured == [None, None]


async def _make_flac(ffmpeg: str, path: Path, graph: str, seconds: int, rate: int) -> None:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"anoisesrc=amplitude=0.0002:duration={seconds}:sample_rate={rate}",
        "-filter_complex", graph, "-c:a", "flac", str(path),
    )
    assert await proc.wait() == 0


async def _duration(ffmpeg: str, path: Path) -> float:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-f", "null", "-",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    stamp = [ln for ln in err.decode().split("time=") if ln[:2].isdigit()][-1][:11]
    h, m, sec = stamp.split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_real_ffmpeg_trims_a_shared_30s_file(hass: HomeAssistant) -> None:
    """A 30 s file with a call only at 20-23 s: offset 20 gives a ~5 s clip with
    the call in it; offset 5 is just the noise floor, so it's dropped as silent."""
    ffmpeg = shutil.which("ffmpeg")
    src_dir = _fresh_dir(Path(hass.config.path("ffmpeg_src_shared")))
    raw = src_dir / "shared.flac"
    await _make_flac(
        ffmpeg, raw,
        "sine=frequency=3000:duration=3:sample_rate=24000,volume=-25dB,adelay=20000[call];"
        "[0][call]amix=inputs=2:duration=first:normalize=0",
        30, 24000,
    )
    cache = AudioCache(hass, _Session(body=raw.read_bytes()), "aaaaaaaaaaaaaabb", ffmpeg_bin=ffmpeg)
    _fresh_dir(cache._dir)

    url = await cache.async_fetch(f"{_SHARED}#t=20")
    assert url is not None and url.endswith(".m4a")
    out = cache._dir / Path(url).name
    assert 4.5 < await _duration(ffmpeg, out) < 5.5
    peak = await cache._measure_peak(out)
    assert peak is not None and peak > -10  # the call, normalized

    assert await cache.async_fetch(f"{_SHARED}#t=5") is None  # nothing but the floor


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


async def test_hung_ffmpeg_is_killed(hass: HomeAssistant, tmp_path: Path, monkeypatch) -> None:
    """An ffmpeg that never finishes is killed after the timeout, and the
    measure and encode steps carry on as if it had failed."""
    pid_file = tmp_path / "pid"
    hung = tmp_path / "ffmpeg"
    hung.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
    hung.chmod(0o755)
    monkeypatch.setattr(audio_cache, "AUDIO_FFMPEG_TIMEOUT_S", 0.5)
    cache = AudioCache(hass, None, SERIAL, ffmpeg_bin=str(hung))

    started = time.monotonic()
    assert await cache._measure_peak(tmp_path / "clip.flac") is None
    assert await cache._run_ffmpeg("-i", "clip.flac", "out.m4a") is None
    assert time.monotonic() - started < 5
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)  # gone, not left running


async def test_missing_ffmpeg_at_run_time(hass: HomeAssistant, tmp_path: Path) -> None:
    """ffmpeg removed after setup: measuring a clip reads as no level instead
    of raising into the poll."""
    cache = AudioCache(hass, None, SERIAL, ffmpeg_bin=str(tmp_path / "gone"))
    assert await cache._measure_peak(tmp_path / "clip.flac") is None
    assert await cache._run_ffmpeg("-version") is None


async def test_oversized_clip_is_skipped(hass: HomeAssistant, monkeypatch) -> None:
    monkeypatch.setattr(audio_cache, "MAX_CLIP_DOWNLOAD_BYTES", 4)
    cache, runs, _ = _cache(hass, "aaaaaaaaaaaaaac6", ffmpeg="ffmpeg", peak=-40.0)
    assert await cache.async_fetch("https://example.com/big.flac?sig=1") is None
    assert not runs
    assert not list(cache._dir.iterdir())
