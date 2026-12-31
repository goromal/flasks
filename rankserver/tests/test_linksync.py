import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import linksync


def _touch(path):
    with open(path, "w") as f:
        f.write("x")


def _sync(res, watches):
    return linksync.sync_links(str(res), watches)


def _links(res):
    return {name: os.readlink(str(res / name))
            for name in os.listdir(str(res))
            if os.path.islink(str(res / name))}


def test_rank_sources_follow_top_membership(tmp_path):
    source = tmp_path / "source"
    res = tmp_path / "res"
    source.mkdir()
    res.mkdir()
    for name in ("a.png", "b.png", "c.png"):
        _touch(source / name)
    _touch(res / "c.png")
    assert linksync.sync_rank_sources(str(res), [(str(source), ["a.png", "b.png"])]) == []
    assert set(_links(res)) == {"a.png", "b.png"}
    assert (res / "c.png").is_file() and not (res / "c.png").is_symlink()
    assert linksync.sync_rank_sources(str(res), [(str(source), ["b.png", "c.png"])]) == [
        "Regular file c.png replaced by rank source link"]
    assert set(_links(res)) == {"b.png", "c.png"}
    assert os.readlink(str(res / "c.png")) == os.path.join(os.path.realpath(str(source)), "c.png")
    assert (source / "c.png").is_file()
    assert linksync.sync_rank_sources(str(res), [(str(source), ["b.png", "c.png"])]) == []


def test_dropped_rank_source_loses_its_links(tmp_path):
    old, new, res = (tmp_path / d for d in ("old", "new", "res"))
    for d in (old, new, res):
        d.mkdir()
    for f in (old / "a.png", old / "b.png", new / "b.png"):
        _touch(f)
    linksync.sync_rank_sources(str(res), [(str(old), ["a.png", "b.png"])])
    assert linksync.sync_rank_sources(
        str(res), [(str(new), ["b.png"]), (str(old), [])]) == []
    assert _links(res) == {"b.png": os.path.join(os.path.realpath(str(new)), "b.png")}
    assert (old / "a.png").is_file()


def test_rank_source_never_deletes_its_own_target(tmp_path):
    res = tmp_path / "res"
    res.mkdir()
    _touch(res / "a.png")
    assert linksync.sync_rank_sources(str(res), [(str(res), ["a.png"])]) == [
        "a.png is the rank source file itself; skipped"]
    assert (res / "a.png").is_file() and not (res / "a.png").is_symlink()


def test_rank_source_keeps_colliding_directory(tmp_path):
    source = tmp_path / "source"
    res = tmp_path / "res"
    source.mkdir()
    res.mkdir()
    _touch(source / "a.png")
    (res / "a.png").mkdir()
    assert linksync.sync_rank_sources(str(res), [(str(source), ["a.png"])]) == [
        "a.png already exists; rank source item skipped"]
    assert (res / "a.png").is_dir()


def test_rank_sources_preserve_other_source_links(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    res = tmp_path / "res"
    for path in (first, second, res):
        path.mkdir()
    _touch(first / "a.png")
    _touch(second / "b.png")
    os.symlink(str(second / "b.png"), str(res / "b.png"))
    assert linksync.sync_rank_sources(str(res), [(str(first), ["a.png"])]) == []
    assert set(_links(res)) == {"a.png", "b.png"}


def test_links_named_by_identity_key(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")
    _touch(stamp / "stamped.t.stamped.d.b.png")
    _touch(stamp / "stamped.u.c.png")
    _touch(stamp / "plain.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    warnings = _sync(res, watches)

    links = _links(res)
    assert set(links) == {"stamped.t.a.png", "stamped.t.b.png"}
    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(stamp / "stamped.t.a.png"))
    assert os.path.realpath(str(res / "stamped.t.b.png")) == os.path.realpath(str(stamp / "stamped.t.stamped.d.b.png"))
    assert warnings == []


def test_regular_file_replaced_by_stamp_link(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.stamped.d.a.png")
    _touch(res / "stamped.t.a.png")
    _touch(res / "other.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    assert _sync(res, watches) == ["Regular file stamped.t.a.png replaced by stamp link"]
    assert set(_links(res)) == {"stamped.t.a.png"}
    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(
        str(stamp / "stamped.t.stamped.d.a.png"))
    assert (res / "other.png").is_file()
    assert sorted(os.listdir(str(res))) == ["other.png", "stamped.t.a.png"]
    assert _sync(res, watches) == []


def test_sub_stamp_rename_retargets_in_place(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    _sync(res, watches)

    os.rename(str(stamp / "stamped.t.a.png"), str(stamp / "stamped.t.stamped.dogs.a.png"))
    before = set(os.listdir(str(res)))
    warnings = _sync(res, watches)

    assert set(os.listdir(str(res))) == before
    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(stamp / "stamped.t.stamped.dogs.a.png"))
    assert warnings == []


def test_removing_sub_stamp_retargets_back(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.stamped.dogs.a.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    _sync(res, watches)
    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(stamp / "stamped.t.stamped.dogs.a.png"))

    os.rename(str(stamp / "stamped.t.stamped.dogs.a.png"), str(stamp / "stamped.t.a.png"))
    warnings = _sync(res, watches)

    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(stamp / "stamped.t.a.png"))
    assert warnings == []


def test_relative_link_target_is_retargeted(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")

    rel = os.path.relpath(str(stamp / "stamped.t.a.png"), str(res))
    os.symlink(rel, str(res / "stamped.t.a.png"))

    os.rename(str(stamp / "stamped.t.a.png"), str(stamp / "stamped.t.stamped.dogs.a.png"))
    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    warnings = _sync(res, watches)

    assert "stamped.t.a.png" in os.listdir(str(res))
    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(stamp / "stamped.t.stamped.dogs.a.png"))
    assert warnings == []


def test_stamp_dir_through_symlink_alias(tmp_path):
    real = tmp_path / "real"
    alias = tmp_path / "alias"
    res = tmp_path / "res"
    real.mkdir()
    res.mkdir()
    os.symlink(str(real), str(alias))
    _touch(real / "stamped.t.a.png")

    watches = [{"stamp_dir": str(alias), "stamp_tag": "t"}]
    _sync(res, watches)

    os.rename(str(real / "stamped.t.a.png"), str(real / "stamped.t.stamped.dogs.a.png"))
    warnings = _sync(res, watches)

    assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(real / "stamped.t.stamped.dogs.a.png"))
    assert warnings == []


def test_deleted_file_link_is_pruned(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    _sync(res, watches)
    assert "stamped.t.a.png" in os.listdir(str(res))

    os.unlink(str(stamp / "stamped.t.a.png"))
    _sync(res, watches)

    assert "stamped.t.a.png" not in os.listdir(str(res))


def test_sub_path_watch_links_subtree_only(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")
    _touch(stamp / "stamped.t.stamped.dogs.b.png")
    _touch(stamp / "stamped.t.stamped.dogs.stamped.pups.c.png")
    _touch(stamp / "stamped.t.stamped.cats.d.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t/dogs"}]
    _sync(res, watches)

    assert set(_links(res)) == {"stamped.t.b.png", "stamped.t.c.png"}


def test_vanished_stamp_dir_keeps_links(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    _sync(res, watches)
    before = set(os.listdir(str(res)))

    os.rename(str(stamp), str(tmp_path / "stamp_moved"))
    warnings = _sync(res, watches)

    assert warnings
    assert any("unreadable" in w for w in warnings)
    assert set(os.listdir(str(res))) == before
    assert os.path.islink(str(res / "stamped.t.a.png"))


def test_no_temp_files_left(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    _sync(res, watches)
    os.rename(str(stamp / "stamped.t.a.png"), str(stamp / "stamped.t.stamped.dogs.a.png"))
    _sync(res, watches)

    assert not any(name.startswith(".") for name in os.listdir(str(res)))


def test_two_watches_same_dir_move_between_paths(tmp_path):
    def _run(order):
        d = tmp_path / ("case_" + "_".join(order))
        stamp = d / "stamp"
        res = d / "res"
        stamp.mkdir(parents=True)
        res.mkdir()
        _touch(stamp / "stamped.t.stamped.dogs.a.png")

        watches_by_tag = {
            "dogs": {"stamp_dir": str(stamp), "stamp_tag": "t/dogs"},
            "cats": {"stamp_dir": str(stamp), "stamp_tag": "t/cats"},
        }
        watches = [watches_by_tag[tag] for tag in order]
        _sync(res, watches)
        os.rename(str(stamp / "stamped.t.stamped.dogs.a.png"), str(stamp / "stamped.t.stamped.cats.a.png"))
        _sync(res, watches)
        assert os.path.realpath(str(res / "stamped.t.a.png")) == os.path.realpath(str(stamp / "stamped.t.stamped.cats.a.png"))

    _run(["dogs", "cats"])
    _run(["cats", "dogs"])


def test_count_owned_links_by_target_path(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    _touch(stamp / "stamped.t.a.png")
    _touch(stamp / "stamped.t.stamped.dogs.b.png")
    _touch(stamp / "stamped.t.stamped.dogs.stamped.pups.c.png")
    _touch(stamp / "stamped.t.stamped.cats.d.png")

    watches = [{"stamp_dir": str(stamp), "stamp_tag": "t"}]
    _sync(res, watches)

    assert linksync.count_owned_links(str(res), str(stamp), "t") == 4
    assert linksync.count_owned_links(str(res), str(stamp), "t/dogs") == 2
    assert linksync.count_owned_links(str(res), str(stamp), "t/dogs/pups") == 1
    assert linksync.count_owned_links(str(res), str(stamp), "u") == 0


def test_incomplete_watch_warns(tmp_path):
    res = tmp_path / "res"
    res.mkdir()
    warnings = _sync(res, [{"stamp_dir": "", "stamp_tag": "t"}])
    assert any("incomplete" in w for w in warnings)


def test_non_str_watch_fields_warn_incomplete(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()

    warnings = _sync(res, [
        {"stamp_dir": 5, "stamp_tag": "t"},
        {"stamp_dir": str(stamp), "stamp_tag": 7},
    ])

    assert len([w for w in warnings if "incomplete" in w]) == 2


def test_count_owned_links_missing_res_dir_returns_zero(tmp_path):
    stamp = tmp_path / "stamp"
    stamp.mkdir()
    _touch(stamp / "stamped.t.a.png")

    assert linksync.count_owned_links(str(tmp_path / "missing"), str(stamp), "t") == 0


def test_sync_links_missing_res_dir_warns_without_raising(tmp_path):
    stamp = tmp_path / "stamp"
    stamp.mkdir()
    _touch(stamp / "stamped.t.a.png")

    warnings = linksync.sync_links(
        str(tmp_path / "missing"), [{"stamp_dir": str(stamp), "stamp_tag": "t"}])

    assert isinstance(warnings, list) and warnings


def test_ambiguous_lost_identity_holds_rank(tmp_path):
    stamp = tmp_path / "stamp"
    res = tmp_path / "res"
    stamp.mkdir()
    res.mkdir()
    watches = [{"stamp_dir": str(stamp), "stamp_tag": "a"}]

    _touch(stamp / "stamped.a.x.png")
    _sync(res, watches)
    assert os.path.realpath(str(res / "stamped.a.x.png")) == os.path.realpath(str(stamp / "stamped.a.x.png"))

    # A different, pre-existing file shares stamped.a.x.png's identity key
    # (legacy data) -- the live link to x is kept and the collision warned.
    _touch(stamp / "stamped.a.stamped.c.x.png")
    warnings = _sync(res, watches)
    assert any("share identity" in w for w in warnings)
    assert os.path.realpath(str(res / "stamped.a.x.png")) == os.path.realpath(str(stamp / "stamped.a.x.png"))

    # x is sub-stamped away; the link dangles and TWO files (c, d) now
    # equally claim its identity -- must not guess, must hold the rank.
    os.rename(str(stamp / "stamped.a.x.png"), str(stamp / "stamped.a.stamped.d.x.png"))
    warnings = _sync(res, watches)

    assert os.path.islink(str(res / "stamped.a.x.png"))
    target = os.readlink(str(res / "stamped.a.x.png"))
    assert os.path.basename(target) == "stamped.a.x.png"
    assert any("not relinking" in w for w in warnings)
