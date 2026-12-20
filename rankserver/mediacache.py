"""Downscaled stand-ins for rankables: still thumbnails and video previews.

Everything lands in one hidden cache directory, keyed by a hash of the source's
real path, mtime and size, so editing or replacing a file invalidates its
entries without any bookkeeping.

Thumbnails are encoded as JPEG unless the image has transparency (PNG then): a
photo's PNG re-encode at 1200px is routinely several times larger than the
original JPEG it was made from, which defeats the point of a thumbnail.

Video previews are low-resolution H.264 re-encodes (or, for videos that are
already light, a plain stream copy) with the index (moov atom) at the front,
so a browser can start playing after the first few hundred kilobytes instead
of fetching the file's tail first. They take seconds to
minutes to build, so they are made by one background worker and the page
falls back to the original until the preview is ready.
"""
import hashlib
import os
import subprocess
import threading

from PIL import Image, ImageOps

THUMB_VERSION = "2"
# Widths the page requests; prune() keeps only these. Comparison cards are at
# most ~540 CSS px wide, so 1200 covers 2x screens.
LIST_WIDTH = 240
COMPARE_WIDTH = 1200
LIGHTBOX_WIDTH = 1600
THUMB_WIDTHS = (LIST_WIDTH, COMPARE_WIDTH, LIGHTBOX_WIDTH)
JPEG_QUALITY = 82
# Previews fit inside this box (either orientation) and are never upscaled.
PREVIEW_MAX_SIDE = 960
PREVIEW_SUFFIX = ".preview.mp4"
# Videos at or below this bitrate (bits/s) and size are not re-encoded: the
# saving is small and transcoding a long one ties the worker up for minutes.
PREVIEW_MIN_BITRATE = 2_000_000
# EXIF orientations that swap width and height on display.
_TRANSPOSED = (5, 6, 7, 8)


def source_key(path, *extra):
    """Hash identifying one version of a file (plus any render parameters)."""
    st = os.stat(path)
    parts = [os.path.realpath(path), str(st.st_mtime_ns), str(st.st_size)]
    parts += [str(e) for e in extra]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def _tmp_path(final):
    # Unique per thread: two requests for the same uncached thumbnail must not
    # write (and os.replace) the same temp file under each other.
    return "{}.{}.{}.tmp".format(final, os.getpid(), threading.get_ident())


def _has_alpha(img):
    return img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info)


def render_thumb(src, dest_base, width):
    """Write a downscaled copy of image `src` to dest_base + ".jpg" or ".png".

    Returns the written path. Raises on any decode/encode failure.
    """
    img = Image.open(src)
    if img.format == "JPEG":
        # Let libjpeg decode at 1/2, 1/4 or 1/8 scale straight away instead of
        # inflating a full 24-megapixel raster only to throw most of it out.
        # draft() keeps the result at least the requested size; request only
        # the dimension that ends up as the displayed width.
        orientation = img.getexif().get(0x0112, 1)
        img.draft("RGB", (1, width) if orientation in _TRANSPOSED else (width, 1))
    # Phone photos (JPEG and HEIC alike) carry their rotation in an EXIF
    # orientation tag that Pillow does not apply on load. The thumbnail is pure
    # display, so bake the rotation in.
    img = ImageOps.exif_transpose(img)
    img.thumbnail((width, 100000000), Image.LANCZOS)
    if _has_alpha(img):
        dest, fmt, opts = dest_base + ".png", "PNG", {}
    else:
        if img.mode != "RGB":
            img = img.convert("RGB")
        # Progressive, so a slow connection paints a full-size blurry image
        # first rather than a slowly growing strip.
        dest, fmt, opts = dest_base + ".jpg", "JPEG", {
            "quality": JPEG_QUALITY, "progressive": True, "optimize": True}
    tmp = _tmp_path(dest)
    try:
        img.save(tmp, format=fmt, **opts)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return dest


def render_poster(src, dest_base, width):
    """Write the first frame of video `src`, scaled to `width`, as JPEG."""
    dest = dest_base + ".jpg"
    tmp = _tmp_path(dest)
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-i", src, "-frames:v", "1", "-vf", f"scale={width}:-2",
             "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "-y", tmp],
            capture_output=True,
        )
        if proc.returncode != 0 or not os.path.exists(tmp):
            raise RuntimeError(proc.stderr.decode(errors="replace").strip()
                               or "ffmpeg produced no frame")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return dest


def cached_thumb(cache_dir, key):
    for ext in (".jpg", ".png"):
        path = os.path.join(cache_dir, key + ext)
        if os.path.exists(path):
            return path
    return None


def thumb(cache_dir, src, width, is_video):
    """Path of the cached thumbnail for `src` at `width`, rendering it if needed."""
    key = source_key(src, width, THUMB_VERSION)
    path = cached_thumb(cache_dir, key)
    if path:
        return path
    os.makedirs(cache_dir, exist_ok=True)
    base = os.path.join(cache_dir, key)
    return render_poster(src, base, width) if is_video else render_thumb(src, base, width)


def moov_first(path):
    """True when an MP4/MOV's index precedes its media data (fast start)."""
    try:
        with open(path, "rb") as f:
            while True:
                head = f.read(8)
                if len(head) < 8:
                    return False
                size = int.from_bytes(head[:4], "big")
                kind = head[4:8]
                if kind == b"moov":
                    return True
                if kind == b"mdat":
                    return False
                if size == 1:
                    size = int.from_bytes(f.read(8), "big")
                    f.seek(size - 16, 1)
                elif size < 8:
                    return False
                else:
                    f.seek(size - 8, 1)
    except OSError:
        return False


def probe(path):
    """(bitrate bits/s, width, height) of a video's first stream; 0s if unknown."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=bit_rate",
             "-of", "default=noprint_wrappers=1", path],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0, 0, 0
    vals = {}
    for line in proc.stdout.splitlines():
        k, _, v = line.partition("=")
        vals[k] = v
    def num(k):
        try:
            return int(vals.get(k, 0))
        except ValueError:
            return 0
    return num("bit_rate"), num("width"), num("height")


def preview_plan(path):
    """How to make a preview that loads meaningfully faster than `path`.

    "transcode" when it is large or high-bitrate; "remux" (copy the streams,
    move the index to the front) when it is already light but its index sits
    at the end, which costs the browser an extra round trip to the file's tail
    before it can play; None when it is fine as it is.
    """
    bitrate, width, height = probe(path)
    if max(width, height) > PREVIEW_MAX_SIDE or bitrate > PREVIEW_MIN_BITRATE:
        return "transcode"
    if not moov_first(path):
        return "remux"
    return None


def preview_command(src, dest, plan):
    head = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", src,
            "-map", "0:v:0", "-map", "0:a:0?"]
    tail = ["-movflags", "+faststart", "-f", "mp4", "-y", dest]
    if plan == "remux":
        return head + ["-c", "copy"] + tail
    box = PREVIEW_MAX_SIDE
    return head + [
        "-vf", f"scale='min({box},iw)':'min({box},ih)'"
               ":force_original_aspect_ratio=decrease:force_divisible_by=2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
        "-maxrate", "1200k", "-bufsize", "2400k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-threads", "2",
    ] + tail


class VideoPreviews:
    """Builds video previews one at a time on a background thread.

    A marker file (<key>.preview.skip) records that a source needs no preview
    (or failed to make one), so it is probed only once per version.
    """

    def __init__(self, cache_dir):
        self.cache_dir = cache_dir
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._queue = []
        self._current = None
        self._urgent = set()
        self._current_urgent = False
        self._proc = None
        self._preempted = False
        self._thread = None

    def _paths(self, src):
        base = os.path.join(self.cache_dir, source_key(src, "preview"))
        return base + PREVIEW_SUFFIX, base + ".preview.skip"

    def ready(self, src):
        """Path of the finished preview for `src`, or None."""
        try:
            path, _ = self._paths(src)
        except OSError:
            return None
        return path if os.path.exists(path) else None

    def request(self, srcs, urgent=False):
        """Queue previews for `srcs` (in order) that are not built or judged yet.

        Urgent requests (what is on screen now, or about to be) go to the
        front. If one arrives while the worker is busy with something else
        that is not urgent, that build is abandoned and re-queued at the back,
        so a long background transcode never holds up the video being looked at.
        """
        with self._lock:
            wanted = []
            for src in srcs:
                try:
                    path, skip = self._paths(src)
                except OSError:
                    continue
                if src != self._current and not (os.path.exists(path) or os.path.exists(skip)):
                    wanted.append(src)
            if urgent:
                self._queue = wanted + [s for s in self._queue if s not in wanted]
                self._urgent = set(wanted)
                if (wanted and self._current is not None and not self._current_urgent
                        and self._proc is not None):
                    self._preempted = True
                    self._proc.terminate()
            else:
                self._queue += [s for s in wanted if s not in self._queue]
            if self._queue and self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
            self._wake.notify()

    def _run(self):
        while True:
            with self._lock:
                while not self._queue:
                    self._wake.wait()
                src = self._current = self._queue.pop(0)
                self._current_urgent = src in self._urgent
                self._preempted = False
            try:
                self._build(src)
            except Exception:
                pass
            with self._lock:
                if self._preempted and src not in self._queue:
                    self._queue.append(src)
                self._current = None
                self._proc = None

    def _build(self, src):
        path, skip = self._paths(src)
        if os.path.exists(path) or os.path.exists(skip):
            return
        os.makedirs(self.cache_dir, exist_ok=True)
        plan = preview_plan(src)
        if plan is None:
            open(skip, "w").close()
            return
        tmp = _tmp_path(path)
        try:
            with self._lock:
                if self._preempted:
                    return
                self._proc = subprocess.Popen(
                    preview_command(src, tmp, plan), stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, preexec_fn=lambda: os.nice(10))
            returncode = self._proc.wait()
            with self._lock:
                if self._preempted:
                    return
            if returncode == 0 and os.path.getsize(tmp) > 0:
                os.replace(tmp, path)
            else:
                # Undecodable here; don't retry this version on every page view.
                open(skip, "w").close()
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        self.prune()

    def prune(self):
        prune(self.cache_dir)


def prune(cache_dir):
    """Delete cache entries whose source version is gone.

    Previews and skip markers are matched against every video in the cache's
    parent directory; thumbnails against every file at the widths the page
    asks for (THUMB_WIDTHS), which also clears out superseded THUMB_VERSIONs.
    """
    try:
        parent = os.path.dirname(cache_dir)
        live = set()
        for name in os.listdir(parent):
            src = os.path.join(parent, name)
            if name.startswith(".") or not os.path.isfile(src):
                continue
            if name.lower().endswith((".mp4", ".mov")):
                live.add(source_key(src, "preview"))
            for width in THUMB_WIDTHS:
                live.add(source_key(src, width, THUMB_VERSION))
        for name in os.listdir(cache_dir):
            if name.split(".", 1)[0] not in live:
                os.remove(os.path.join(cache_dir, name))
    except OSError:
        pass
