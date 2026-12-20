import os
import shutil
import subprocess
import sys
import time

import pytest
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mediacache

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                  reason="ffmpeg/ffprobe not on PATH")


def _photo(path, size=(800, 600), mode="RGB", exif_orientation=None):
    img = Image.new(mode, size, (200, 100, 50, 255)[:len(mode)])
    kwargs = {}
    if exif_orientation:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        kwargs["exif"] = exif
    img.save(path, **kwargs)
    return path


def test_opaque_thumb_is_jpeg_at_requested_width(tmp_path):
    src = _photo(str(tmp_path / "a.jpg"), size=(3000, 2000))
    out = mediacache.thumb(str(tmp_path / "cache"), src, 600, is_video=False)
    assert out.endswith(".jpg")
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert img.size == (600, 400)


def test_png_without_alpha_still_thumbs_to_jpeg(tmp_path):
    src = _photo(str(tmp_path / "a.png"), size=(1600, 1600))
    out = mediacache.thumb(str(tmp_path / "cache"), src, 400, is_video=False)
    assert out.endswith(".jpg")


def test_transparent_thumb_keeps_alpha_as_png(tmp_path):
    src = _photo(str(tmp_path / "a.png"), size=(1600, 800), mode="RGBA")
    out = mediacache.thumb(str(tmp_path / "cache"), src, 400, is_video=False)
    assert out.endswith(".png")
    with Image.open(out) as img:
        assert img.mode == "RGBA"
        assert img.size == (400, 200)


def test_rotated_jpeg_draft_keeps_full_display_width(tmp_path):
    # Stored 4000x1000 landscape, displayed 1000x4000 portrait. draft() must
    # reduce against the dimension that becomes the display width.
    src = _photo(str(tmp_path / "a.jpg"), size=(4000, 1000), exif_orientation=6)
    out = mediacache.thumb(str(tmp_path / "cache"), src, 900, is_video=False)
    with Image.open(out) as img:
        assert img.size == (900, 3600)


def test_thumb_is_cached_and_invalidated_by_edits(tmp_path):
    cache = str(tmp_path / "cache")
    src = _photo(str(tmp_path / "a.jpg"))
    first = mediacache.thumb(cache, src, 200, is_video=False)
    assert mediacache.thumb(cache, src, 200, is_video=False) == first
    time.sleep(0.01)
    _photo(src, size=(400, 400))
    second = mediacache.thumb(cache, src, 200, is_video=False)
    assert second != first
    assert not [n for n in os.listdir(cache) if n.endswith(".tmp")]


def _box(kind, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def test_moov_first(tmp_path):
    fast = tmp_path / "fast.mp4"
    fast.write_bytes(_box(b"ftyp", b"isom") + _box(b"moov", b"x" * 20) + _box(b"mdat", b"y" * 50))
    slow = tmp_path / "slow.mp4"
    slow.write_bytes(_box(b"ftyp", b"isom") + _box(b"free") + _box(b"mdat", b"y" * 50) + _box(b"moov"))
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"\x00\x00")
    assert mediacache.moov_first(str(fast))
    assert not mediacache.moov_first(str(slow))
    assert not mediacache.moov_first(str(junk))


def _video(path, size, faststart, bitrate="200k", seconds=1):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", f"testsrc=size={size}:rate=10", "-t", str(seconds),
           "-c:v", "libx264", "-b:v", bitrate, "-pix_fmt", "yuv420p"]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    subprocess.run(cmd + ["-y", path], check=True)
    return path


def _wait_for(pred, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.1)
    return False


@needs_ffmpeg
def test_poster_is_a_scaled_jpeg_frame(tmp_path):
    src = _video(str(tmp_path / "v.mp4"), "640x360", faststart=True)
    out = mediacache.thumb(str(tmp_path / "cache"), src, 320, is_video=True)
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert img.size == (320, 180)


@needs_ffmpeg
def test_preview_downscales_portrait_without_upscaling(tmp_path):
    src = _video(str(tmp_path / "tall.mp4"), "1080x1920", faststart=False)
    dest = str(tmp_path / "out.mp4")
    subprocess.run(mediacache.preview_command(src, dest, "transcode"), check=True, capture_output=True)
    _, w, h = mediacache.probe(dest)
    assert (w, h) == (540, 960)
    assert mediacache.moov_first(dest)
    small = _video(str(tmp_path / "small.mp4"), "320x240", faststart=False)
    subprocess.run(mediacache.preview_command(small, dest, "transcode"), check=True, capture_output=True)
    assert mediacache.probe(dest)[1:] == (320, 240)


@needs_ffmpeg
def test_previews_build_skip_and_prune(tmp_path):
    res = tmp_path / "res"
    res.mkdir()
    cache = str(res / ".rankthumbs")
    big = _video(str(res / "big.mp4"), "1280x720", faststart=True)
    small = _video(str(res / "small.mp4"), "320x240", faststart=True, bitrate="100k")
    previews = mediacache.VideoPreviews(cache)
    previews.request([big, small])
    assert _wait_for(lambda: previews.ready(big) and not previews._queue and previews._current is None)
    # Already small and fast-start: judged not worth a preview.
    assert previews.ready(small) is None
    assert [n for n in os.listdir(cache) if n.endswith(".preview.skip")]
    built = previews.ready(big)
    os.remove(big)
    previews.prune()
    assert not os.path.exists(built)
    # small.mp4 is still present, so its skip marker survives.
    assert [n for n in os.listdir(cache) if n.endswith(".preview.skip")]


def test_urgent_requests_jump_the_backlog(tmp_path, monkeypatch):
    previews = mediacache.VideoPreviews(str(tmp_path / "cache"))
    # No worker thread: only the queue ordering is under test.
    monkeypatch.setattr(mediacache.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: None})())
    names = []
    for n in "abcd":
        p = tmp_path / f"{n}.mp4"
        p.write_bytes(b"x")
        names.append(str(p))
    a, b, c, d = names
    previews.request([a, b, c], urgent=False)
    previews.request([d, b], urgent=True)
    assert previews._queue == [d, b, a, c]
    previews.request([a, d], urgent=False)
    assert previews._queue == [d, b, a, c]


def test_prune_drops_stale_and_superseded_thumbs(tmp_path):
    res = tmp_path / "res"
    res.mkdir()
    cache = str(res / ".rankthumbs")
    keep = _photo(str(res / "keep.jpg"))
    gone = _photo(str(res / "gone.jpg"))
    kept = mediacache.thumb(cache, keep, mediacache.LIST_WIDTH, is_video=False)
    dropped = mediacache.thumb(cache, gone, mediacache.LIST_WIDTH, is_video=False)
    odd_width = mediacache.thumb(cache, keep, 333, is_video=False)
    old_version = os.path.join(cache, "0" * 40 + ".png")
    open(old_version, "w").close()
    os.remove(gone)
    mediacache.prune(cache)
    assert os.listdir(cache) == [os.path.basename(kept)]
    assert not any(os.path.exists(p) for p in (dropped, odd_width, old_version))


@needs_ffmpeg
def test_light_video_with_trailing_index_is_remuxed(tmp_path):
    src = _video(str(tmp_path / "v.mp4"), "320x240", faststart=False, bitrate="100k")
    assert mediacache.preview_plan(src) == "remux"
    dest = str(tmp_path / "out.mp4")
    subprocess.run(mediacache.preview_command(src, dest, "remux"), check=True, capture_output=True)
    assert mediacache.moov_first(dest)
    assert mediacache.probe(dest)[1:] == (320, 240)


@needs_ffmpeg
def test_urgent_request_preempts_background_transcode(tmp_path):
    res = tmp_path / "res"
    res.mkdir()
    previews = mediacache.VideoPreviews(str(res / ".rankthumbs"))
    slow = _video(str(res / "slow.mp4"), "1920x1080", faststart=True, bitrate="4M", seconds=20)
    now = _video(str(res / "now.mp4"), "1280x720", faststart=True)
    previews.request([slow], urgent=False)
    assert _wait_for(lambda: previews._proc is not None)
    previews.request([now], urgent=True)
    assert _wait_for(lambda: previews.ready(now), timeout=30)
    assert not previews.ready(slow)
    # The abandoned build is re-queued and finishes afterwards.
    assert _wait_for(lambda: previews.ready(slow), timeout=120)
