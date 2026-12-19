import io
import os

import pytest
from PIL import Image

import regions
import runner


def _png(size, color):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _src(tmp_path, size=(200, 160), color=(10, 20, 30)):
    p = tmp_path / "src.png"
    p.write_bytes(_png(size, color))
    return str(p)


def test_parse_empty_is_none():
    assert regions.parse(None) is None
    assert regions.parse([]) is None


def test_parse_coerces_and_defaults_prompt():
    got = regions.parse([{"x": "8", "y": 0, "w": 64, "h": 64}])
    assert got == [{"x": 8, "y": 0, "w": 64, "h": 64, "prompt": ""}]


@pytest.mark.parametrize("raw", [
    {"x": 0},                                       # not a list
    [{"x": 0, "y": 0, "w": 8}],                     # missing h
    [{"x": 0, "y": 0, "w": "a", "h": 8}],           # not a number
    [{"x": 0, "y": 0, "w": 8, "h": 8, "prompt": 3}],
    ["nope"],
    [{"x": 0, "y": 0, "w": 8, "h": 8}] * (regions.MAX_REGIONS + 1),
])
def test_parse_rejects_malformed(raw):
    with pytest.raises(ValueError):
        regions.parse(raw)


def test_resolve_single_region_is_a_plain_crop_with_its_own_prompt():
    rect, prompt, norm = regions.resolve(
        [{"x": 13, "y": 27, "w": 100, "h": 100, "prompt": "hat"}], "main", 200, 160)
    assert rect == {"x": 8, "y": 24, "w": 104, "h": 104}
    assert prompt == "hat"
    assert norm == [{**rect, "prompt": "hat"}]
    assert not regions.is_chain(norm)


def test_resolve_single_region_without_prompt_uses_the_main_one():
    _, prompt, _ = regions.resolve(
        [{"x": 0, "y": 0, "w": 64, "h": 64, "prompt": ""}], "main", 200, 160)
    assert prompt == "main"


def test_resolve_single_whole_image_region_is_no_crop():
    rect, _, _ = regions.resolve(
        [{"x": 0, "y": 0, "w": 200, "h": 160}], "main", 200, 160)
    assert rect is None


def test_resolve_several_regions_is_a_chain_of_normalised_rects():
    rect, prompt, norm = regions.resolve(
        [{"x": 13, "y": 27, "w": 100, "h": 100, "prompt": "a"},
         {"x": 0, "y": 0, "w": 200, "h": 160, "prompt": ""}], "main", 200, 160)
    assert rect is None and prompt == "main"
    assert regions.is_chain(norm)
    assert norm[0] == {"x": 8, "y": 24, "w": 104, "h": 104, "prompt": "a"}
    # A whole-image region inside a chain keeps its box rather than vanishing.
    assert norm[1] == {"x": 0, "y": 0, "w": 200, "h": 160, "prompt": ""}


def test_resolve_rejects_a_bad_rect():
    with pytest.raises(ValueError):
        regions.resolve([{"x": 0, "y": 0, "w": 0, "h": 8}], "", 200, 160)


def test_run_applies_each_region_in_order_with_its_prompt(tmp_path):
    src = _src(tmp_path)
    chain = [{"x": 0, "y": 0, "w": 64, "h": 64, "prompt": "red"},
             {"x": 128, "y": 96, "w": 64, "h": 64, "prompt": ""}]
    colors = {"red": (255, 0, 0), "main": (0, 0, 255)}
    calls = []

    def run_pass(image, prompt, on_progress):
        calls.append((image, prompt))
        # The staged crop exists while the pass runs.
        assert os.path.exists(os.path.join(str(tmp_path), image))
        on_progress(50)
        return _png((32, 32), colors[prompt])

    progress = []
    data, fit_info, passes = regions.run(
        src, chain, "main", str(tmp_path), 0, run_pass,
        on_progress=progress.append)
    assert [p for _, p in calls] == ["red", "main"]
    assert progress == [25, 75]
    assert fit_info is None
    assert [px for px, _ in passes] == [64 * 64, 64 * 64]
    with Image.open(io.BytesIO(data)) as im:
        assert im.size == (200, 160)
        assert im.getpixel((10, 10)) == (255, 0, 0)
        assert im.getpixel((150, 120)) == (0, 0, 255)
        assert im.getpixel((100, 80)) == (10, 20, 30)
    # Staged crops and the working canvas are all reaped.
    assert os.listdir(str(tmp_path / "crop")) == []


def test_run_later_region_sees_the_earlier_result(tmp_path):
    src = _src(tmp_path)
    chain = [{"x": 0, "y": 0, "w": 128, "h": 128, "prompt": "a"},
             {"x": 64, "y": 64, "w": 64, "h": 64, "prompt": "b"}]
    seen = []

    def run_pass(image, prompt, on_progress):
        with Image.open(os.path.join(str(tmp_path), image)) as im:
            seen.append(im.convert("RGB").getpixel((0, 0)))
        return _png((16, 16), (255, 255, 0) if prompt == "a" else (0, 255, 0))

    data, _, _ = regions.run(src, chain, "", str(tmp_path), 0, run_pass)
    assert seen == [(10, 20, 30), (255, 255, 0)]
    with Image.open(io.BytesIO(data)) as im:
        assert im.getpixel((10, 10)) == (255, 255, 0)
        assert im.getpixel((100, 100)) == (0, 255, 0)


def test_run_stops_before_the_next_pass_when_cancelled(tmp_path):
    src = _src(tmp_path)
    chain = [{"x": 0, "y": 0, "w": 64, "h": 64, "prompt": "a"},
             {"x": 64, "y": 64, "w": 64, "h": 64, "prompt": "b"}]
    calls = []

    def run_pass(image, prompt, on_progress):
        calls.append(prompt)
        return _png((16, 16), (1, 2, 3))

    with pytest.raises(runner.RunnerError, match="cancelled"):
        regions.run(src, chain, "", str(tmp_path), 0, run_pass,
                    cancelled=lambda: bool(calls))
    assert calls == ["a"]
    assert os.listdir(str(tmp_path / "crop")) == []


def test_run_failure_reaps_the_working_canvas(tmp_path):
    src = _src(tmp_path)
    chain = [{"x": 0, "y": 0, "w": 64, "h": 64, "prompt": "a"},
             {"x": 64, "y": 64, "w": 64, "h": 64, "prompt": "b"}]

    def run_pass(image, prompt, on_progress):
        raise runner.RunnerError("boom")

    with pytest.raises(runner.RunnerError):
        regions.run(src, chain, "", str(tmp_path), 0, run_pass)
    assert os.listdir(str(tmp_path / "crop")) == []


def _noisy(tmp_path, size):
    import random
    rnd = random.Random(3)
    im = Image.new("RGB", size)
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                for _ in range(size[0] * size[1])])
    p = tmp_path / "big.png"
    im.save(str(p), "PNG")
    return str(p)


def test_run_shrinks_the_canvas_once_to_the_tightest_region(tmp_path):
    src = _noisy(tmp_path, (400, 400))
    chain = [{"x": 0, "y": 0, "w": 400, "h": 200, "prompt": "a"},
             {"x": 0, "y": 200, "w": 64, "h": 64, "prompt": "b"}]

    def run_pass(image, prompt, on_progress):
        return _png((32, 32), (9, 9, 9))

    data, fit_info, _ = regions.run(src, chain, "", str(tmp_path), 20 * 1024,
                                    run_pass)
    assert fit_info["from"] == [400, 400]
    assert fit_info["scale"] < 1.0
    with Image.open(io.BytesIO(data)) as im:
        assert list(im.size) == fit_info["to"]
