import io
import os

from PIL import Image

import eta
import queue_store
import runner


def _drain(sched):
    """Run the scheduler loop synchronously (no real thread/sleep)."""
    sched._loop()


def _make(tmp_path, execute, gaps):
    store = queue_store.QueueStore(str(tmp_path))
    sched = queue_store.Scheduler(
        store, client=object(), workflow_dir=str(tmp_path),
        workflow_kinds={}, input_dir=str(tmp_path), output_dir=str(tmp_path),
        run_lock=runner.RunLock(), rest_gap=30, execute=execute,
        sleep=lambda s: gaps.append(s), load_patch=lambda *a, **k: ({}, 400, 800))
    return store, sched


def test_runs_jobs_in_order_and_records(tmp_path):
    order = []

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        order.append(cid)
        return b"IMG"

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen", "eta_pixels": 100})
    store.add_job({"workflow": "imggen", "eta_pixels": 200})
    _drain(sched)
    data = store.read()
    assert [r["status"] for r in data["results"]] == ["success", "success"]
    assert len(eta.load_history(str(tmp_path))) == 2


def test_continue_on_failure(tmp_path):
    calls = []

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        calls.append(1)
        if len(calls) == 1:
            raise runner.RunnerError("boom")
        return b"IMG"

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen"})
    store.add_job({"workflow": "imggen"})
    _drain(sched)
    statuses = [r["status"] for r in store.read()["results"]]
    assert statuses == ["failed", "success"]


def test_gap_between_but_not_after_last(tmp_path):
    gaps = []

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return b"IMG"

    store, sched = _make(tmp_path, execute, gaps)
    store.add_job({"workflow": "imggen"})
    store.add_job({"workflow": "imggen"})
    _drain(sched)
    assert gaps == [30]  # one gap for two jobs


def test_resume_finalizes_leftover_current(tmp_path):
    store = queue_store.QueueStore(str(tmp_path))
    data = store.read()
    data["active"] = True
    data["current"] = {"id": "abc", "workflow": "imggen", "status": "running",
                       "started_at": eta.now_iso()}
    store._write(data)

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return b"IMG"

    _, sched = _make(tmp_path, execute, [])
    sched._loop()
    results = store.read()["results"]
    assert results and results[0]["id"] == "abc"
    assert results[0]["status"] == "failed"


def test_remote_edit_job_staged_by_default(tmp_path, monkeypatch):
    # A queued edit job whose input is a remote image must be staged even when
    # no stage_remote is injected (run() does not pass one). Regression guard
    # for "edit workflow requires an input image" on remote edit queue jobs.
    seen = {}

    def fake_execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                     on_output=None):
        return b"IMG"

    def fake_load_patch(path, prompt, w, h, image=None, basename=None):
        seen["image"] = image
        return ({}, 400, 800)

    # The fake must actually write the file, as the real stager does: _run_job
    # now resolves every edit job's image to a real path so it can be fitted.
    def _stage(input_dir, host, path):
        rel = os.path.join("wormhole", "h", "staged.png")
        dest = os.path.join(input_dir, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(_png((32, 32), (1, 2, 3)))
        return rel

    monkeypatch.setattr(queue_store, "stage_remote_image", _stage)
    store = queue_store.QueueStore(str(tmp_path))
    sched = queue_store.Scheduler(
        store, client=object(), workflow_dir=str(tmp_path),
        workflow_kinds={"e": "edit"}, input_dir=str(tmp_path),
        output_dir=str(tmp_path), run_lock=runner.RunLock(), rest_gap=30,
        execute=fake_execute, sleep=lambda s: None, load_patch=fake_load_patch)
    store.add_job({"workflow": "e", "kind": "edit", "image": "",
                   "remote_image": {"host": "h", "path": "/x/y.png"}})
    sched._loop()
    assert seen["image"] == "wormhole/h/staged.png"
    assert store.read()["results"][0]["status"] == "success"


def _png(size, color):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def test_cropped_queue_job_writes_composite_and_crop(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(_png((200, 160), (10, 20, 30)))

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (200, 100, 50))

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "a.png",
                   "rect": {"x": 64, "y": 32, "w": 64, "h": 64},
                   "eta_pixels": 200 * 160})
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "success"
    with Image.open(store.crop_image_path(res["id"])) as im:
        assert im.size == (64, 64)
    # Previews are built with the job, not on the gallery's first request.
    assert os.path.exists(store.image_path(res["id"]) + ".thumb.jpg")
    assert os.path.exists(store.crop_image_path(res["id"]) + ".thumb.jpg")
    with Image.open(store.image_path(res["id"])) as im:
        assert im.size == (200, 160)
        assert im.getpixel((64, 32)) == (200, 100, 50)
        assert im.getpixel((63, 32)) == (10, 20, 30)


def test_queue_job_basename_reaches_the_graph_and_the_composite(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(_png((200, 160), (10, 20, 30)))
    outdir = tmp_path / "out"
    seen = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (200, 100, 50))

    def load_patch(path, prompt, w, h, image=None, basename=None):
        seen["basename"] = basename
        return ({}, 400, 800)

    store = queue_store.QueueStore(str(tmp_path))
    sched = queue_store.Scheduler(
        store, client=object(), workflow_dir=str(tmp_path), workflow_kinds={},
        input_dir=str(tmp_path), output_dir=str(outdir),
        run_lock=runner.RunLock(), rest_gap=30, execute=execute,
        sleep=lambda s: None, load_patch=load_patch)
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "a.png",
                   "rect": {"x": 64, "y": 32, "w": 64, "h": 64},
                   "basename": "seaside"})
    _drain(sched)
    assert store.read()["results"][0]["status"] == "success"
    assert seen["basename"] == "seaside"
    saved = list(outdir.iterdir())
    assert len(saved) == 1 and saved[0].name.startswith("seaside-")


def test_staged_crop_is_deleted_after_the_job(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(_png((200, 160), (10, 20, 30)))

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (1, 2, 3))

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "a.png",
                   "rect": {"x": 0, "y": 0, "w": 64, "h": 64}})
    _drain(sched)
    crop_dir = tmp_path / "crop"
    assert not crop_dir.exists() or list(crop_dir.iterdir()) == []


def test_cropped_queue_job_records_rect_area_as_eta_pixels(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(_png((200, 160), (10, 20, 30)))

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (1, 2, 3))

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "a.png",
                   "rect": {"x": 0, "y": 0, "w": 64, "h": 64},
                   "eta_pixels": 200 * 160})
    _drain(sched)
    hist = eta.load_history(str(tmp_path))
    assert hist[-1]["pixels"] == 64 * 64


def test_queue_cropped_job_saves_the_composite_to_the_output_dir(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(_png((200, 160), (10, 20, 30)))

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (200, 100, 50))

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "a.png",
                   "rect": {"x": 64, "y": 32, "w": 64, "h": 64}})
    _drain(sched)
    saved = [p for p in tmp_path.iterdir() if p.name.startswith("a-edit-")]
    assert len(saved) == 1
    with Image.open(str(saved[0])) as im:
        assert im.size == (200, 160)
        assert im.getpixel((64, 32)) == (200, 100, 50)
    # The result points at that composite in place, for re-feeding.
    res = store.read()["results"][0]
    assert res["output_ref"] == saved[0].name + " [output]"


def test_queue_job_records_where_saveimage_put_its_output(tmp_path):
    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        on_output("sub/o_00001_.png [output]")
        return b"IMG"

    store, sched = _make(tmp_path, execute, [])
    store.add_job({"workflow": "imggen"})
    _drain(sched)
    res = store.snapshot([])["results"][0]
    assert res["output_ref"] == "sub/o_00001_.png [output]"


# --- input-size ceiling -----------------------------------------------------

def _noisy_png(size):
    """A PNG that does not compress, so budget tests are not vacuous."""
    import random
    rnd = random.Random(7)
    im = Image.new("RGB", size)
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                for _ in range(size[0] * size[1])])
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _make_bounded(tmp_path, execute, max_bytes, load_patch=None):
    store = queue_store.QueueStore(str(tmp_path))
    sched = queue_store.Scheduler(
        store, client=object(), workflow_dir=str(tmp_path),
        workflow_kinds={}, input_dir=str(tmp_path), output_dir=str(tmp_path),
        run_lock=runner.RunLock(), rest_gap=30, execute=execute,
        sleep=lambda s: None,
        load_patch=load_patch or (lambda *a, **k: ({}, 400, 800)),
        max_input_bytes=max_bytes)
    return store, sched


def test_oversize_whole_image_queue_job_is_fitted_and_reaped(tmp_path):
    (tmp_path / "big.png").write_bytes(_noisy_png((600, 600)))
    seen = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (1, 2, 3))

    def load_patch(path, prompt, w, h, image=None, basename=None):
        seen["image"] = image
        return ({}, 400, 800)

    store, sched = _make_bounded(tmp_path, execute, 20 * 1024, load_patch)
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "big.png"})
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "success"
    assert seen["image"].startswith("fit" + os.sep)
    assert res["fit"]["to"] != [600, 600]
    assert res["fit"]["from"] == [600, 600]
    # The staged intermediate is consumed, so nothing is left behind.
    fit_dir = tmp_path / "fit"
    assert not fit_dir.exists() or list(fit_dir.iterdir()) == []


def test_oversize_cropped_queue_job_composites_into_a_shrunk_canvas(tmp_path):
    (tmp_path / "big.png").write_bytes(_noisy_png((600, 600)))

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (200, 100, 50))

    store, sched = _make_bounded(tmp_path, execute, 20 * 1024)
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "big.png",
                   "rect": {"x": 0, "y": 0, "w": 512, "h": 512}})
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "success"
    scale = res["fit"]["scale"]
    with Image.open(store.image_path(res["id"])) as im:
        assert im.size == (round(600 * scale), round(600 * scale))


def test_whole_image_queue_job_within_budget_is_untouched(tmp_path):
    (tmp_path / "small.png").write_bytes(_png((64, 64), (10, 20, 30)))
    seen = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return _png((64, 64), (1, 2, 3))

    def load_patch(path, prompt, w, h, image=None, basename=None):
        seen["image"] = image
        return ({}, 400, 800)

    store, sched = _make_bounded(tmp_path, execute, 1024 * 1024, load_patch)
    store.add_job({"workflow": "imggen", "kind": "edit", "image": "small.png"})
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "success"
    assert seen["image"] == "small.png"
    assert res["fit"] is None
    assert not (tmp_path / "fit").exists()


def test_non_edit_queue_job_is_untouched(tmp_path):
    def execute(client, graph, cid, on_progress=None, on_prompt_id=None, on_events=None,
                on_output=None):
        return b"IMG"

    store, sched = _make_bounded(tmp_path, execute, 20 * 1024)
    # No kind == "edit", so the image is never resolved -- a nonexistent path
    # must not turn into a failure the way it would for an edit job.
    store.add_job({"workflow": "imggen", "image": "does-not-exist.png"})
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "success"


class _CancelClient:
    def __init__(self):
        self.interrupted = []

    def interrupt(self, prompt_id):
        self.interrupted.append(prompt_id)


class _AbortableEvents:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


def _make_cancel(tmp_path, execute):
    store = queue_store.QueueStore(str(tmp_path))
    client = _CancelClient()
    sched = queue_store.Scheduler(
        store, client=client, workflow_dir=str(tmp_path),
        workflow_kinds={}, input_dir=str(tmp_path), output_dir=str(tmp_path),
        run_lock=runner.RunLock(), rest_gap=30, execute=execute,
        sleep=lambda s: None, load_patch=lambda *a, **k: ({}, 400, 800))
    return store, sched, client


def test_cancel_running_job_interrupts_and_records_cancelled(tmp_path):
    events = _AbortableEvents()
    holder = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None,
                on_events=None, on_output=None):
        if holder.get("ran"):
            return b"IMG"
        holder["ran"] = True
        on_events(events)
        on_prompt_id("pid-1")
        assert holder["sched"].cancel(holder["jid"]) == "cancelling"
        assert events.aborted
        raise RuntimeError("socket closed")

    store, sched, client = _make_cancel(tmp_path, execute)
    holder["sched"] = sched
    holder["jid"] = store.add_job({"workflow": "imggen"})
    other = store.add_job({"workflow": "imggen"})
    _drain(sched)
    results = store.read()["results"]
    assert client.interrupted == ["pid-1"]
    assert [(r["id"], r["status"]) for r in results][0] == (holder["jid"], "cancelled")
    # The cancel targets only its own job; the queue keeps draining.
    assert results[1]["id"] == other and results[1]["status"] == "success"


def test_cancel_before_prompt_id_interrupts_once_submitted(tmp_path):
    events = _AbortableEvents()
    holder = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None,
                on_events=None, on_output=None):
        assert holder["sched"].cancel(holder["jid"]) == "cancelling"
        assert client.interrupted == []
        on_events(events)
        assert events.aborted
        on_prompt_id("pid-2")
        raise RuntimeError("socket closed")

    store, sched, client = _make_cancel(tmp_path, execute)
    holder["sched"] = sched
    holder["jid"] = store.add_job({"workflow": "imggen"})
    _drain(sched)
    assert client.interrupted == ["pid-2"]
    assert store.read()["results"][0]["status"] == "cancelled"


def test_cancel_pending_job_removes_it(tmp_path):
    store, sched, client = _make_cancel(tmp_path, lambda *a, **k: b"IMG")
    jid = store.add_job({"workflow": "imggen"})
    assert sched.cancel(jid) == "removed"
    assert store.read()["jobs"] == []
    assert sched.cancel(jid) is None
    assert client.interrupted == []


def _state(store):
    return queue_store.queue_state(store.read())


def test_pause_finishes_current_and_keeps_pending_for_resume(tmp_path):
    holder = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None,
                on_events=None, on_output=None):
        if not holder.get("paused"):
            holder["paused"] = True
            holder["sched"].stop()
            assert _state(holder["store"]) == "pausing"
        return b"IMG"

    store, sched, client = _make_cancel(tmp_path, execute)
    holder.update(sched=sched, store=store)
    store.set_active(True)
    first = store.add_job({"workflow": "imggen"})
    second = store.add_job({"workflow": "imggen"})
    _drain(sched)
    data = store.read()
    # The running job is allowed to finish; nothing is interrupted.
    assert [(r["id"], r["status"]) for r in data["results"]] == [(first, "success")]
    assert [j["id"] for j in data["jobs"]] == [second]
    assert client.interrupted == []
    assert _state(store) == "paused"
    # Resuming clears the pause. (start() does both of these via _spawn.)
    store.set_active(True)
    assert _state(store) == "running"
    sched._stop.clear()
    _drain(sched)
    assert store.read()["results"][-1]["id"] == second
    assert _state(store) == "idle"


def test_cancel_all_interrupts_current_and_cancels_pending(tmp_path):
    events = _AbortableEvents()
    holder = {}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None,
                on_events=None, on_output=None):
        on_events(events)
        on_prompt_id("pid-9")
        holder["sched"].cancel_all()
        assert events.aborted
        raise RuntimeError("socket closed")

    store, sched, client = _make_cancel(tmp_path, execute)
    holder["sched"] = sched
    store.set_active(True)
    running = store.add_job({"workflow": "imggen", "prompt": "a"})
    pending = store.add_job({"workflow": "imggen", "prompt": "b"})
    _drain(sched)
    data = store.read()
    assert client.interrupted == ["pid-9"]
    assert data["jobs"] == []
    assert {r["id"]: r["status"] for r in data["results"]} == {
        running: "cancelled", pending: "cancelled"}
    assert _state(store) == "cancelled"
    # A cancelled job's definition survives, so it can be loaded and requeued.
    assert store.job_definition(pending)["prompt"] == "b"
    # Clearing the results wipes it.
    store.clear_results()
    assert store.job_definition(pending) is None


def test_cancel_all_on_a_stopped_queue_cancels_pending(tmp_path):
    store, sched, client = _make_cancel(tmp_path, lambda *a, **k: b"IMG")
    jid = store.add_job({"workflow": "imggen"})
    sched.cancel_all()
    assert store.read()["jobs"] == []
    assert store.read()["results"][0]["id"] == jid
    assert client.interrupted == []
    assert _state(store) == "cancelled"


def test_resume_after_restart_honours_a_requested_pause(tmp_path):
    store, sched, client = _make_cancel(tmp_path, lambda *a, **k: b"IMG")
    store.add_job({"workflow": "imggen"})
    data = store.read()
    data.update(active=True, halt="pause",
                current={"id": "abc", "workflow": "imggen", "status": "running",
                         "started_at": eta.now_iso()})
    store._write(data)
    assert sched.resume() is False
    data = store.read()
    assert data["active"] is False and len(data["jobs"]) == 1
    assert data["results"][0]["status"] == "failed"
    assert _state(store) == "paused"


def test_job_definition_covers_pending_running_and_finished(tmp_path):
    store = queue_store.QueueStore(str(tmp_path))
    spec = {"workflow": "edit", "kind": "edit", "prompt": "p", "width": 1,
            "height": 2, "basename": "n", "image": "",
            "remote_image": {"host": "h", "path": "/x.png"},
            "rect": {"x": 0, "y": 0, "w": 8, "h": 8}, "regions": None,
            "eta_pixels": 5}
    jid = store.add_job(spec)
    want = {k: v for k, v in spec.items() if k != "eta_pixels"}
    assert store.job_definition(jid) == want
    store.pop_next()
    assert store.job_definition(jid) == want
    store.finish_current("success")
    assert store.job_definition(jid) == want
    assert store.job_definition("nope") is None


def _chain_job(**kw):
    job = {"workflow": "imggen", "kind": "edit", "image": "a.png",
           "prompt": "main",
           "regions": [{"x": 0, "y": 0, "w": 64, "h": 64, "prompt": "red"},
                       {"x": 128, "y": 96, "w": 64, "h": 64, "prompt": ""}]}
    job.update(kw)
    return job


def test_multi_region_queue_job_chains_one_pass_per_region(tmp_path):
    (tmp_path / "a.png").write_bytes(_png((200, 160), (10, 20, 30)))
    prompts = []

    def load_patch(path, prompt, w, h, image=None, basename=None):
        prompts.append(prompt)
        return ({"prompt": prompt}, 400, 800)

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None,
                on_events=None, on_output=None):
        on_progress(100)
        return _png((32, 32), {"red": (255, 0, 0), "main": (0, 0, 255)}[graph["prompt"]])

    store, sched = _make_bounded(tmp_path, execute, 0, load_patch)
    store.add_job(_chain_job(basename="multi"))
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "success", res
    assert prompts == ["red", "main"]
    with Image.open(store.image_path(res["id"])) as im:
        assert im.size == (200, 160)
        assert im.getpixel((10, 10)) == (255, 0, 0)
        assert im.getpixel((150, 120)) == (0, 0, 255)
        assert im.getpixel((100, 80)) == (10, 20, 30)
    # The composite is the re-feedable result; there is no single model crop.
    assert res["output_ref"].startswith("multi-")
    assert not os.path.exists(store.crop_image_path(res["id"]))
    # ETA history learns each pass on its own.
    hist = eta.load_history(str(tmp_path))
    assert [h["pixels"] for h in hist] == [64 * 64, 64 * 64]


def test_cancel_during_a_multi_region_job_skips_the_remaining_passes(tmp_path):
    (tmp_path / "a.png").write_bytes(_png((200, 160), (10, 20, 30)))
    holder = {"calls": 0}

    def execute(client, graph, cid, on_progress=None, on_prompt_id=None,
                on_events=None, on_output=None):
        holder["calls"] += 1
        on_prompt_id("pid-%d" % holder["calls"])
        holder["sched"].cancel(holder["jid"])
        return _png((32, 32), (1, 2, 3))

    store, sched, client = _make_cancel(tmp_path, execute)
    holder["sched"] = sched
    holder["jid"] = store.add_job(_chain_job())
    _drain(sched)
    res = store.read()["results"][0]
    assert res["status"] == "cancelled"
    assert holder["calls"] == 1
