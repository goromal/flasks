"""Run a single ComfyUI job, decoupled from where its output/progress go.

Both the single-job JobStore and the queue Scheduler call execute(); callbacks
route progress and the prompt id to whichever store owns the job. RunLock keeps
the two from driving ComfyUI's one GPU at the same time.
"""
import os
import threading
import time

import image_refs


class RunnerError(Exception):
    pass


class OutOfMemoryError(RunnerError):
    """ComfyUI reported a CUDA OOM. Often transient on a small GPU: the
    allocator fragments across back-to-back jobs, and ComfyUI unloads every
    model after an OOM, so an immediate retry usually succeeds."""


def _is_oom(data):
    text = "%s %s" % (data.get("exception_type", ""),
                      data.get("exception_message", ""))
    return "OutOfMemoryError" in text or "out of memory" in text.lower()


class RunLock:
    """Process-wide non-blocking guard shared by the single-job path and the
    queue scheduler."""

    def __init__(self):
        self._lock = threading.Lock()

    def try_acquire(self):
        return self._lock.acquire(blocking=False)

    def release(self):
        try:
            self._lock.release()
        except RuntimeError:
            pass

    def busy(self):
        if self._lock.acquire(blocking=False):
            self._lock.release()
            return False
        return True


def fetch_image(client, prompt_id, on_output=None):
    """First output image's bytes for a finished prompt, or None.

    on_output receives the image's picker value (see image_refs) when ComfyUI
    saved it to its output dir, so a caller can re-feed the file in place.
    """
    entry = client.history(prompt_id).get(prompt_id)
    if not entry:
        return None
    for _node_id, out in entry.get("outputs", {}).items():
        for img in out.get("images", []):
            kind = img.get("type", "output")
            data = client.view(img["filename"], img.get("subfolder", ""), kind)
            if on_output and kind == "output":
                on_output(os.path.join(img.get("subfolder", ""), img["filename"])
                          + image_refs.OUTPUT_SUFFIX)
            return data
    return None


def execute(client, graph, client_id, on_progress=None, on_prompt_id=None,
            sleep=time.sleep, oom_retries=1, on_events=None, on_output=None):
    """Submit graph, follow progress to completion, return the output image
    bytes. Raises RunnerError on execution error, interruption, or missing
    output. A CUDA OOM is retried up to oom_retries times before it is raised.
    on_events receives the event stream before submission so a canceller can
    abort() a blocked recv. on_output: see fetch_image."""
    for attempt in range(oom_retries + 1):
        try:
            return _execute_once(client, graph, client_id, on_progress,
                                 on_prompt_id, sleep, on_events, on_output)
        except OutOfMemoryError:
            if attempt == oom_retries:
                raise


def _execute_once(client, graph, client_id, on_progress, on_prompt_id, sleep,
                  on_events=None, on_output=None):
    client.free()
    events = client.connect_events(client_id)
    try:
        if on_events:
            on_events(events)
        prompt_id = client.submit(graph, client_id)
        if on_prompt_id:
            on_prompt_id(prompt_id)
        while True:
            msg = events.recv()
            mtype = msg.get("type")
            data = msg.get("data", {}) or {}
            if mtype == "progress":
                mx = data.get("max") or 0
                val = data.get("value") or 0
                if on_progress:
                    on_progress(int(val * 100 / mx) if mx else 0)
            elif mtype == "execution_error" and data.get("prompt_id") == prompt_id:
                err = OutOfMemoryError if _is_oom(data) else RunnerError
                raise err(str(data.get("exception_message", "execution error")))
            elif mtype == "execution_interrupted" and data.get("prompt_id") == prompt_id:
                raise RunnerError("interrupted")
            elif mtype == "executing" and data.get("node") is None \
                    and data.get("prompt_id") == prompt_id:
                break
            elif mtype == "execution_success" and data.get("prompt_id") == prompt_id:
                break
        # ComfyUI emits completion slightly before /history is queryable; retry.
        for _ in range(20):
            img = fetch_image(client, prompt_id, on_output)
            if img is not None:
                return img
            sleep(0.5)
        raise RunnerError("no output image")
    finally:
        events.close()
