"""Multi-region edits: several rects, each with its own instruction, applied to
one image.

Edit models take one image and one instruction, so there is no single graph
that edits three places three different ways. A multi-region job is instead a
chain of ordinary cropped edits over a working copy of the source: region 1 is
cropped, edited and pasted back, then region 2 is cropped from *that* result,
and so on. Overlapping regions therefore compose in list order -- a later
region sees, and may repaint, what an earlier one produced -- which is the
order the picker numbers them in.

A one-region job is not a chain: resolve() turns it back into the plain
rect + prompt the cropped path has always run, so it keeps that path's raw
model-output preview and crash recovery.

Regions are dicts -- {"x", "y", "w", "h", "prompt"} -- in source-image pixels,
the rect shape crop.py uses plus the region's own instruction. An empty prompt
means "use the job's main prompt", so one instruction can be stamped onto
several places without retyping it.
"""
import os
import time
import uuid

from PIL import Image

import crop
import fit
import runner

# A guard rail, not a design limit: each region is a full model run, and a
# runaway client should not be able to queue an hour of GPU in one job.
MAX_REGIONS = 16


def parse(raw):
    """Shape-check a client's region list without needing image dimensions.

    Returns a list of region dicts, or None for 'no regions'. Raises ValueError
    on anything malformed. Rects are only normalised by resolve(), because a
    remote image's dimensions are unknown until the job stages it.
    """
    if not raw:
        return None
    if not isinstance(raw, list) or len(raw) > MAX_REGIONS:
        raise ValueError("invalid regions")
    out = []
    for r in raw:
        if not isinstance(r, dict):
            raise ValueError("invalid regions")
        prompt = r.get("prompt") or ""
        if not isinstance(prompt, str):
            raise ValueError("invalid regions")
        try:
            rect = {k: int(r[k]) for k in ("x", "y", "w", "h")}
        except (TypeError, KeyError, ValueError, OverflowError):
            raise ValueError("invalid regions")
        out.append({**rect, "prompt": prompt})
    return out


def resolve(regions, prompt, img_w, img_h):
    """Normalise regions against the image; return (rect, prompt, regions).

    ``regions`` comes back normalised, whatever its length, since that is what
    the picker should be shown again. For a single region ``rect`` and
    ``prompt`` are what the ordinary cropped path runs -- its rect (None for
    the whole image) and its prompt, falling back to the main one. For several,
    ``rect`` is None and the list is a chain for run(); see is_chain().
    Raises ValueError on a rect crop.normalize_rect rejects.
    """
    norm = []
    for r in regions:
        rect = crop.normalize_rect(r, img_w, img_h)
        norm.append({**(rect or {"x": 0, "y": 0, "w": img_w, "h": img_h}),
                     "prompt": r.get("prompt") or ""})
    if is_chain(norm):
        return None, prompt, norm
    return (crop.normalize_rect(norm[0], img_w, img_h),
            norm[0]["prompt"] or prompt, norm)


def is_chain(regions):
    """True when the regions need run(), not the single-crop path."""
    return bool(regions) and len(regions) > 1


def eta_parts(regions):
    """Pixel count of each pass, for per-pass ETA prediction."""
    return [r["w"] * r["h"] for r in regions]


def run(source_path, regions, prompt, input_dir, max_bytes, run_pass,
        cancelled=lambda: False, on_progress=None):
    """Apply every region in order; return (composite PNG bytes, fit, passes).

    ``run_pass(image, prompt, on_progress)`` submits one cropped edit -- LoadImage
    reads ``image``, an input-dir-relative path -- and returns the model's
    output bytes. It is the caller's, so each store keeps its own progress,
    prompt-id and cancellation wiring.

    ``fit`` is the {scale, from, to} the working canvas was shrunk by, or None.
    The canvas is shrunk once, up front, to the smallest scale any region needs
    to meet the byte ceiling: the reason crop.composite shrinks its base
    applies here too, and doing it per pass would move every later region's
    coordinates under it. A region that still overflows after that (bytes do
    not scale exactly with pixels) is fitted again on its own and its output
    stretched back into its box by composite().

    ``passes`` is [(pixels, seconds)] per region, for ETA history: recording
    the whole chain as one sample would teach the estimator that a small rect
    takes as long as five of them.
    """
    scale = min([crop.plan(source_path, r, max_bytes).scale for r in regions]
                + [1.0])
    work_rel = os.path.join(crop.CROP_SUBDIR, uuid.uuid4().hex + "-work.png")
    work = os.path.join(input_dir, work_rel)
    os.makedirs(os.path.dirname(work), exist_ok=True)
    with Image.open(source_path) as src:
        base = fit.upright(src).convert("RGB")
        full = base.size
        if scale != 1.0:
            base = base.resize((max(int(round(base.width * scale)), 1),
                                max(int(round(base.height * scale)), 1)),
                               Image.LANCZOS)
        size = base.size
        base.save(work, "PNG")
    fit_info = ({"scale": scale, "from": list(full), "to": list(size)}
                if scale != 1.0 else None)
    passes = []
    n = len(regions)
    try:
        for i, r in enumerate(regions):
            if cancelled():
                # The runner's own error, so the stores' existing cancel
                # handling needs no new case.
                raise runner.RunnerError("cancelled")
            rect = crop.scale_rect(r, scale, size) if scale != 1.0 else r
            staged, res = crop.stage(input_dir, work, rect, max_bytes)
            started = time.monotonic()
            try:
                img = run_pass(
                    staged, r.get("prompt") or prompt,
                    lambda pct, i=i: on_progress and on_progress((i * 100 + pct) // n))
            finally:
                try:
                    os.remove(os.path.join(input_dir, staged))
                except OSError:
                    pass
            passes.append((res.size[0] * res.size[1], time.monotonic() - started))
            data = crop.composite(work, rect, img)
            with open(work, "wb") as f:
                f.write(data)
        with open(work, "rb") as f:
            return f.read(), fit_info, passes
    finally:
        try:
            os.remove(work)
        except OSError:
            pass

