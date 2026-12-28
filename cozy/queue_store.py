"""Persisted multi-job queue for cozy plus the scheduler that drains it.

queue.json holds the pending job list, the running job, and finished results;
per-job output images live under <state_dir>/queue/<id>.png, each with a small
<id>.png.thumb.jpg preview for the gallery. QueueStore owns the
file (atomic temp+replace, RLock); Scheduler (added in a later change) runs the
jobs.
"""
import json
import os
import sys
import threading
import uuid

import crop
import eta
import fit
import image_refs
import image_size
import regions as regions_mod
import runner
import thumbnail
import workflows

REST_GAP_SECONDS = 30
MAX_REMOTE_IMAGE_BYTES = 50 * 1024 * 1024


def stage_remote_image(input_dir, host, rpath, max_bytes=MAX_REMOTE_IMAGE_BYTES):
    """Fetch a remote image into the input dir; return the input-relative path
    handed to ComfyUI's LoadImage. The sha1 prefix keeps files from different
    remote dirs with the same basename from colliding. Shared by the single-job
    path (cozy.generate) and the queue Scheduler so both stage identically."""
    import hashlib

    import heif
    import wormhole
    data = wormhole.read_file(host, rpath, max_bytes=max_bytes)
    digest = hashlib.sha1(rpath.encode("utf-8")).hexdigest()[:8]
    name = os.path.basename(rpath)
    if heif.is_heif(name):
        # ComfyUI's LoadImage cannot read HEIF, nor can crop.stage's Pillow
        # round-trip further down. Convert once, here, so nothing past this
        # point has to know HEIF exists. The digest still hashes the original
        # remote path, so collision behaviour is unchanged.
        data = heif.to_png_bytes(data)
        name = os.path.splitext(name)[0] + ".png"
    rel = os.path.join("wormhole", host or "local", digest + "-" + name)
    dest = os.path.join(input_dir, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    return rel


def queue_state(data):
    """One word for what the queue is doing, so a client need not re-derive it:
    running / pausing (finishing the current job) / paused (pending jobs kept,
    resumable) / cancelled / idle."""
    halt = data.get("halt")
    if data.get("active"):
        return "pausing" if halt == "pause" else "running"
    if halt == "cancel":
        return "cancelled"
    if halt == "pause" and data.get("jobs"):
        return "paused"
    return "idle"


class QueueStore:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.queue_path = os.path.join(state_dir, "queue.json")
        self.images_dir = os.path.join(state_dir, "queue")
        os.makedirs(self.images_dir, exist_ok=True)
        self._lock = threading.RLock()

    # -- persistence ---------------------------------------------------------

    def _default(self):
        # halt records why the queue last stopped on request: "pause" keeps the
        # pending jobs for a resume, "cancel" moved them to the results. None
        # means it was never stopped, or drained on its own.
        return {"active": False, "gap_until": None, "current": None,
                "jobs": [], "results": [], "halt": None}

    def _read(self):
        try:
            with open(self.queue_path) as f:
                return {**self._default(), **json.load(f)}
        except (OSError, ValueError):
            return self._default()

    def _write(self, data):
        tmp = self.queue_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.queue_path)

    def read(self):
        with self._lock:
            return self._read()

    def image_path(self, job_id):
        return os.path.join(self.images_dir, job_id + ".png")

    def crop_image_path(self, job_id):
        """The raw model output of a cropped edit; image_path holds the
        composite that is shown as the job's primary result."""
        return os.path.join(self.images_dir, job_id + "-crop.png")

    def thumbnail_path(self, path):
        """The preview of a result file (image_path or crop_image_path), built
        on first use and kept beside it. None when it cannot be built, so the
        caller can fall back to the file itself."""
        thumb = path + ".thumb.jpg"
        if os.path.exists(thumb):
            return thumb
        tmp = "%s.%s.tmp" % (thumb, uuid.uuid4().hex)
        try:
            data = thumbnail.make(path)
            with open(tmp, "wb") as f:
                f.write(data)
            with self._lock:
                # clear_results may have run during the decode; do not leave a
                # preview behind for a result that is gone.
                if not os.path.exists(path):
                    os.remove(tmp)
                    return None
                os.replace(tmp, thumb)
            return thumb
        except Exception as e:  # noqa: BLE001 - a preview is never essential
            print("cozy: no thumbnail for %s: %s" % (path, e), file=sys.stderr)
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None

    def build_thumbnails(self, job_id):
        """Build a finished job's previews ahead of the gallery asking."""
        for path in (self.image_path(job_id), self.crop_image_path(job_id)):
            if os.path.exists(path):
                self.thumbnail_path(path)

    # -- queue editing -------------------------------------------------------

    def add_job(self, spec):
        with self._lock:
            data = self._read()
            job = dict(spec)
            job["id"] = uuid.uuid4().hex
            job["status"] = "queued"
            data["jobs"].append(job)
            self._write(data)
            return job["id"]

    def remove_job(self, job_id):
        with self._lock:
            data = self._read()
            data["jobs"] = [j for j in data["jobs"] if j.get("id") != job_id]
            self._write(data)

    def clear_results(self):
        with self._lock:
            data = self._read()
            for j in data["results"]:
                for path in (self.image_path(j["id"]), self.crop_image_path(j["id"])):
                    for p in (path, path + ".thumb.jpg"):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
            data["results"] = []
            self._write(data)

    def has_pending(self):
        return bool(self.read()["jobs"])

    def job_definition(self, job_id):
        """The spec a pending, running or finished job was queued with, in the
        shape /api/queue/add accepts, or None for an unknown id."""
        data = self.read()
        found = [j for j in data["jobs"] + [data.get("current")] + data["results"]
                 if j and j.get("id") == job_id]
        if not found:
            return None
        j = found[0]
        return {k: j.get(k) for k in ("workflow", "kind", "prompt", "width",
                                      "height", "basename", "image",
                                      "remote_image", "rect", "regions")}

    # -- scheduler mutators --------------------------------------------------

    def set_active(self, active):
        with self._lock:
            data = self._read()
            data["active"] = bool(active)
            if active:
                data["halt"] = None
            self._write(data)

    def set_halt(self, halt):
        with self._lock:
            data = self._read()
            data["halt"] = halt
            self._write(data)

    def cancel_all(self):
        """Cancel the whole queue: every pending job becomes a cancelled
        result (so its definition can still be loaded back), and the running
        one is flagged like cancel_job. Returns the running job's ComfyUI
        prompt id, "" when one is running but not yet submitted, or None when
        nothing is running."""
        with self._lock:
            data = self._read()
            now = eta.now_iso()
            for job in data["jobs"]:
                job.update(status="cancelled", error="cancelled",
                           finished_at=now, duration=None)
                data["results"].append(job)
            data["jobs"] = []
            data["halt"] = "cancel"
            current = data.get("current")
            if current:
                current["cancel_requested"] = True
            self._write(data)
            return (current.get("prompt_id") or "") if current else None

    def set_gap_until(self, iso):
        with self._lock:
            data = self._read()
            data["gap_until"] = iso
            self._write(data)

    def pop_next(self):
        with self._lock:
            data = self._read()
            if not data["jobs"]:
                data["current"] = None
                self._write(data)
                return None
            job = data["jobs"].pop(0)
            job["status"] = "running"
            job["progress"] = 0
            job["prompt_id"] = None
            job["started_at"] = eta.now_iso()
            data["current"] = job
            self._write(data)
            return job

    def set_current_progress(self, pct):
        with self._lock:
            data = self._read()
            if data.get("current"):
                data["current"]["progress"] = pct
                self._write(data)

    def set_current_prompt_id(self, prompt_id):
        """Record the ComfyUI prompt id; True if a cancel was already requested
        (the caller must then interrupt it, since cancel_job saw no id)."""
        with self._lock:
            data = self._read()
            if data.get("current"):
                data["current"]["prompt_id"] = prompt_id
                self._write(data)
                return bool(data["current"].get("cancel_requested"))
            return False

    def cancel_job(self, job_id):
        """Cancel a pending or running job.

        Returns (state, prompt_id): state is "removed" for a pending job,
        "cancelling" for the current one (prompt_id is its ComfyUI prompt, or
        None if not yet submitted), or None when the id is neither."""
        with self._lock:
            data = self._read()
            if any(j.get("id") == job_id for j in data["jobs"]):
                data["jobs"] = [j for j in data["jobs"] if j.get("id") != job_id]
                self._write(data)
                return "removed", None
            current = data.get("current")
            if current and current.get("id") == job_id:
                current["cancel_requested"] = True
                self._write(data)
                return "cancelling", current.get("prompt_id")
            return None, None

    def current_cancel_requested(self):
        current = self.read().get("current")
        return bool(current and current.get("cancel_requested"))

    def finish_current(self, status, error=None, output=None, fit=None,
                       output_ref=None):
        with self._lock:
            data = self._read()
            job = data.get("current")
            if not job:
                return None
            dur = eta.seconds_since(job.get("started_at"))
            job.update(status=status, error=error, output=output, fit=fit,
                       output_ref=output_ref, finished_at=eta.now_iso(),
                       duration=dur)
            data["results"].append(job)
            data["current"] = None
            self._write(data)
            return dur

    def clear_current(self):
        with self._lock:
            data = self._read()
            data["current"] = None
            self._write(data)

    def fail_leftover_current(self, error):
        """A job left 'running' by a crash is finalized as failed on resume."""
        if self.read().get("current"):
            self.finish_current("failed", error=error)

    # -- API view ------------------------------------------------------------

    def snapshot(self, history):
        data = self.read()

        def pred(job):
            return eta.predict_job(history, job.get("workflow"),
                                   job.get("eta_pixels") or 0,
                                   job.get("eta_parts"))

        jobs = [{"id": j["id"], "workflow": j.get("workflow"),
                 "prompt": j.get("prompt", ""), "kind": j.get("kind"),
                 "width": j.get("width"), "height": j.get("height"),
                 "basename": j.get("basename"), "eta": pred(j),
                 "regions": len(j.get("regions") or [])}
                for j in data["jobs"]]
        current = None
        c = data.get("current")
        if c:
            hist_total = pred(c)
            rem = eta.blend(hist_total, eta.seconds_since(c.get("started_at")),
                            c.get("progress", 0))
            current = {"id": c["id"], "workflow": c.get("workflow"),
                       "prompt": c.get("prompt", ""),
                       "basename": c.get("basename"),
                       "progress": c.get("progress", 0), "eta": rem}
        # basename rides along on the running job and the results, not just the
        # pending ones, so a client watching a batch can say which named job is
        # in flight and which produced each image.
        results = [{"id": j["id"], "workflow": j.get("workflow"),
                    "prompt": j.get("prompt", ""), "status": j.get("status"),
                    "basename": j.get("basename"),
                    "error": j.get("error"), "duration": j.get("duration"),
                    "fit": j.get("fit"),
                    # The result's picker value in the output dir, for
                    # re-feeding it as the next edit's input in place.
                    "output_ref": j.get("output_ref"),
                    "has_image": os.path.exists(self.image_path(j["id"])),
                    "has_crop": os.path.exists(self.crop_image_path(j["id"]))}
                   for j in data["results"]]
        return {"active": data["active"], "gap_until": data["gap_until"],
                "state": queue_state(data), "jobs": jobs, "current": current,
                "results": results}


class Scheduler:
    """Drains a QueueStore: runs each job through runner.execute, records ETA,
    waits rest_gap between jobs, continues past failures. sleep/execute/
    load_patch/stage_remote are injectable for deterministic tests."""

    def __init__(self, store, client, workflow_dir, workflow_kinds,
                 input_dir, output_dir, run_lock, rest_gap=REST_GAP_SECONDS,
                 execute=runner.execute, sleep=None,
                 load_patch=workflows.load_and_patch, stage_remote=None,
                 max_input_bytes=fit.DEFAULT_MAX_BYTES):
        self.store = store
        self.client = client
        self.workflow_dir = workflow_dir
        self.workflow_kinds = workflow_kinds
        self.input_dir = input_dir
        self.output_dir = output_dir
        self.run_lock = run_lock
        self.rest_gap = rest_gap
        self.max_input_bytes = max_input_bytes
        self._execute = execute
        self._sleep = sleep
        self._load_patch = load_patch
        self._stage_remote = stage_remote
        self._stop = threading.Event()
        self._thread = None
        self._events_lock = threading.Lock()
        self._events = None

    def start(self):
        """Begin draining the queue in a background thread. False if busy."""
        if not self.run_lock.try_acquire():
            return False
        self.store.set_active(True)
        self._spawn()
        return True

    def resume(self):
        """After a restart, resume a queue whose persisted active flag is set."""
        data = self.store.read()
        if not data.get("active"):
            return False
        if data.get("halt"):
            # It was told to stop before the restart; stay stopped.
            self.store.fail_leftover_current("interrupted")
            self.store.set_active(False)
            return False
        if not self.run_lock.try_acquire():
            return False
        self._spawn()
        return True

    def stop(self):
        """Pause: finish the running job, keep the pending ones for a resume."""
        self.store.set_halt("pause")
        self._stop.set()

    def cancel_all(self):
        """Stop now: interrupt the running job and cancel every pending one."""
        prompt_id = self.store.cancel_all()
        self._stop.set()
        if prompt_id is not None:
            self._interrupt_current(prompt_id)

    def cancel(self, job_id):
        """Cancel job_id: drop it if pending; if running, interrupt it in
        ComfyUI and unblock the runner so the job finishes as cancelled.
        Returns the QueueStore.cancel_job state."""
        state, prompt_id = self.store.cancel_job(job_id)
        if state == "cancelling":
            self._interrupt_current(prompt_id)
        return state

    def _interrupt_current(self, prompt_id):
        if prompt_id:
            self.client.interrupt(prompt_id)
        with self._events_lock:
            if self._events is not None:
                self._events.abort()

    def _on_events(self, events):
        with self._events_lock:
            self._events = events
            if self.store.current_cancel_requested():
                events.abort()

    def _on_prompt_id(self, prompt_id):
        if self.store.set_current_prompt_id(prompt_id):
            self.client.interrupt(prompt_id)

    def is_active(self):
        return self.store.read().get("active", False)

    def _spawn(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _wait(self, secs):
        if self._sleep is not None:
            self._sleep(secs)
        else:
            self._stop.wait(secs)

    def _loop(self):
        try:
            self.store.fail_leftover_current("interrupted")
            while not self._stop.is_set():
                job = self.store.pop_next()
                if job is None:
                    break
                self._run_job(job)
                if self._stop.is_set() or not self.store.has_pending():
                    break
                self.store.set_gap_until(eta.now_iso())
                self._wait(self.rest_gap)
                self.store.set_gap_until(None)
        finally:
            self.store.set_active(False)
            self.store.clear_current()
            self.run_lock.release()

    def _write_outputs(self, job_id, img, source_path, rect, basename=None,
                       scale=1.0, saved_ref=None):
        """Model output first, then the composite: a composite failure must not
        cost the result the GPU actually produced.

        The composite is computed BEFORE the primary file is opened. Opening it
        first would truncate it, so a failure in composite() would leave a
        zero-byte file behind -- and snapshot() reports has_image from the
        file's mere existence, which would put a broken thumbnail in the
        results gallery for a job that failed.

        Returns the result's picker value in the output dir: ``saved_ref``
        (where SaveImage put the model output) for a whole-image run, the
        composite's own file for a cropped one, or None if neither exists.
        """
        if not rect:
            with open(self.store.image_path(job_id), "wb") as f:
                f.write(img)
            return saved_ref
        with open(self.store.crop_image_path(job_id), "wb") as f:
            f.write(img)
        composited = crop.composite(source_path, rect, img, scale)
        with open(self.store.image_path(job_id), "wb") as f:
            f.write(composited)
        # See JobStore._write_outputs: the composite must reach the output dir
        # to be re-feedable, since SaveImage only ever saw the crop.
        if self.output_dir:
            rel = crop.save_composite(self.output_dir, source_path, composited,
                                      basename)
            return rel + image_refs.OUTPUT_SUFFIX
        return None

    def _run_chain(self, job, source_path, chain):
        """A multi-region job: one cropped edit per region over a working
        copy, finished like any other result. See regions.run."""
        path = os.path.join(self.workflow_dir, job["workflow"] + ".api.json")
        basename = job.get("basename") or None

        def run_pass(image, prompt, on_progress):
            graph, _, _ = self._load_patch(
                path, prompt, job.get("width", 400), job.get("height", 800),
                image=image, basename=basename)
            return self._execute(self.client, graph, uuid.uuid4().hex,
                                 on_progress=on_progress,
                                 on_prompt_id=self._on_prompt_id,
                                 on_events=self._on_events)

        composited, fit_info, passes = regions_mod.run(
            source_path, chain, job.get("prompt", ""), self.input_dir,
            self.max_input_bytes, run_pass,
            cancelled=self.store.current_cancel_requested,
            on_progress=self.store.set_current_progress)
        with open(self.store.image_path(job["id"]), "wb") as f:
            f.write(composited)
        output_ref = None
        if self.output_dir:
            output_ref = crop.save_composite(
                self.output_dir, source_path, composited,
                basename) + image_refs.OUTPUT_SUFFIX
        self.store.build_thumbnails(job["id"])
        self.store.finish_current(
            "success", output="queue/" + job["id"] + ".png", fit=fit_info,
            output_ref=output_ref)
        for pixels, secs in passes:
            eta.record_completion(self.store.state_dir, job["workflow"],
                                  pixels, secs)

    def _run_job(self, job):
        staged_path = None
        try:
            image = job.get("image") or ""
            eta_pixels = job.get("eta_pixels")
            remote = job.get("remote_image")
            if remote:
                stager = self._stage_remote or (
                    lambda h, p: stage_remote_image(self.input_dir, h, p))
                image = stager(remote.get("host") or "", remote.get("path") or "")
                dims = image_size.image_size(os.path.join(self.input_dir, image))
                eta_pixels = dims[0] * dims[1] if dims else 0
            # The rect is normalised here rather than only at add time: a remote
            # image's dimensions are unknown until it has been staged, just
            # above. Normalising is idempotent, so re-running it over a rect
            # that /api/queue/add already normalised is a no-op. The same is
            # true of the size ceiling, which additionally cannot be applied at
            # add time because the bytes do not exist yet.
            rect = job.get("rect")
            regions = job.get("regions")
            run_prompt = job.get("prompt", "")
            source_path = None
            dims = None
            res = None
            fit_info = None
            fit_from = None
            if job.get("kind") == "edit":
                # Resolved for every edit job, not just cropped ones: fitting a
                # whole image needs its real path, which the relative picker
                # value alone does not give.
                source_path = image_refs.resolve(self.input_dir,
                                                 self.output_dir, image)
                if not source_path:
                    raise ValueError("valid input image required")
                dims = image_size.image_size(source_path)
                if regions:
                    if dims is None:
                        raise ValueError("cannot read input image")
                    rect, run_prompt, regions = regions_mod.resolve(
                        regions, run_prompt, dims[0], dims[1])
                    if regions_mod.is_chain(regions):
                        self._run_chain(job, source_path, regions)
                        return
                elif rect:
                    # Only a crop needs dimensions; a whole image that
                    # image_size cannot parse is still perfectly loadable, and
                    # failing it here would reject inputs that work today.
                    if dims is None:
                        raise ValueError("cannot read input image")
                    rect = crop.normalize_rect(rect, dims[0], dims[1])
            if rect:
                eta_pixels = rect["w"] * rect["h"]
                image, res = crop.stage(self.input_dir, source_path, rect,
                                        self.max_input_bytes)
                staged_path = os.path.join(self.input_dir, image)
                fit_from = [rect["w"], rect["h"]]
            elif source_path:
                rel, res = fit.stage_whole(self.input_dir, source_path,
                                           self.max_input_bytes)
                if rel:
                    image = rel
                    staged_path = os.path.join(self.input_dir, rel)
                fit_from = list(dims) if dims else None
            if res is not None and res.resized:
                fit_info = {"scale": res.scale, "to": list(res.size),
                            "from": fit_from or list(res.size)}
                # See cozy.generate: ETA history is keyed on what the model
                # actually sees, and a resized input is fewer pixels.
                eta_pixels = res.size[0] * res.size[1]
            path = os.path.join(self.workflow_dir, job["workflow"] + ".api.json")
            basename = job.get("basename") or None
            graph, width, height = self._load_patch(
                path, run_prompt, job.get("width", 400),
                job.get("height", 800), image=image, basename=basename)
            record_pixels = eta_pixels if eta_pixels is not None else width * height
            client_id = uuid.uuid4().hex
            if self.store.current_cancel_requested():
                raise runner.RunnerError("cancelled")
            saved = []
            img = self._execute(self.client, graph, client_id,
                                on_progress=self.store.set_current_progress,
                                on_prompt_id=self._on_prompt_id,
                                on_events=self._on_events,
                                on_output=saved.append)
            output_ref = self._write_outputs(
                job["id"], img, source_path, rect, basename,
                (fit_info or {}).get("scale", 1.0),
                saved[0] if saved else None)
            self.store.build_thumbnails(job["id"])
            dur = self.store.finish_current(
                "success", output="queue/" + job["id"] + ".png", fit=fit_info,
                output_ref=output_ref)
            if dur is not None:
                eta.record_completion(self.store.state_dir, job["workflow"],
                                      record_pixels or 0, dur)
        except Exception as e:  # noqa: BLE001 - failure surfaces in results
            if self.store.current_cancel_requested():
                self.store.finish_current("cancelled", error="cancelled")
            else:
                self.store.finish_current("failed", error=str(e))
        finally:
            with self._events_lock:
                self._events = None
            # Consumed intermediate; see JobStore._run.
            if staged_path:
                try:
                    os.remove(staged_path)
                except OSError:
                    pass
