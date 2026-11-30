import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fileops import (
    IdentityConflictError,
    build_stamped,
    delete_subtree,
    files_at_path,
    files_under_path,
    identity_index,
    identity_key,
    join_stamp_path,
    parse_stamped,
    move_subtree,
    rename_to_path,
    replace_segment,
    split_stamp_path,
    stamp_tree,
    substamp_counts,
)

# Keep in lockstep with rankserver/tests/test_stamp_paths.py.
PARSE_VECTORS = [
    ("photo.png", [], "photo.png"),
    ("stamped.animals.photo.png", ["animals"], "photo.png"),
    ("stamped.animals.stamped.dogs.photo.png", ["animals", "dogs"], "photo.png"),
    ("stamped.a.stamped.b.stamped.c.x.tar.gz", ["a", "b", "c"], "x.tar.gz"),
    ("stamped.a.stamped.png", ["a"], "stamped.png"),
    ("stamped..x.png", [""], "x.png"),
    ("stamped.my stamp.clip.mp4", ["my stamp"], "clip.mp4"),
    ("stamped.nodot", [], "stamped.nodot"),
    ("stamped.a.", [], "stamped.a."),
]


@pytest.mark.parametrize("name,path,base", PARSE_VECTORS)
def test_parse_vectors(name, path, base):
    assert parse_stamped(name) == (path, base)
    assert build_stamped(path, base) == name


def test_split_stamp_path():
    assert split_stamp_path("animals/dogs") == ["animals", "dogs"]
    assert split_stamp_path("animals") == ["animals"]
    assert split_stamp_path("") == [""]


def test_replace_segment():
    assert replace_segment(["a", "b", "c"], 1, "x") == ["a", "x", "c"]
    assert replace_segment(["a"], 0, "x") == ["x"]


def test_join_stamp_path():
    assert join_stamp_path(["a", "b"]) == "a/b"
    assert join_stamp_path(["a"]) == "a"
    assert join_stamp_path([""]) == ""


LISTING = [
    "plain.png",
    "stamped.a.x.png",
    "stamped.a.stamped.d.y.png",
    "stamped.a.stamped.d.z.png",
    "stamped.a.stamped.d.stamped.p.v.png",
    "stamped.a.stamped.c.w.png",
    "stamped.b.q.png",
]


def test_files_at_path_is_exact():
    assert files_at_path(LISTING, ["a"]) == ["stamped.a.x.png"]
    assert files_at_path(LISTING, ["a", "d"]) == [
        "stamped.a.stamped.d.y.png",
        "stamped.a.stamped.d.z.png",
    ]


def test_substamp_counts_include_descendants():
    assert list(substamp_counts(LISTING, ["a"]).items()) == [("d", 3), ("c", 1)]
    assert substamp_counts(LISTING, ["a", "d"]) == {"p": 1}
    assert substamp_counts(LISTING, ["b"]) == {}


def _touch(d, name, body="x"):
    with open(os.path.join(d, name), "w") as f:
        f.write(body)


def test_rename_to_path_adds_substamp(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    assert rename_to_path(d, "stamped.a.x.png", ["a", "dogs"]) == "stamped.a.stamped.dogs.x.png"
    assert sorted(os.listdir(d)) == ["stamped.a.stamped.dogs.x.png"]


def test_rename_to_path_removes_substamp(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.stamped.dogs.x.png")
    assert rename_to_path(d, "stamped.a.stamped.dogs.x.png", ["a"]) == "stamped.a.x.png"
    assert os.listdir(d) == ["stamped.a.x.png"]


def test_rename_to_path_same_path_is_noop(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    assert rename_to_path(d, "stamped.a.x.png", ["a"]) == "stamped.a.x.png"
    assert os.listdir(d) == ["stamped.a.x.png"]


def test_rename_to_path_copy_keeps_original(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    rename_to_path(d, "stamped.a.x.png", ["b"], copy=True)
    assert sorted(os.listdir(d)) == ["stamped.a.x.png", "stamped.b.x.png"]


def test_rename_to_path_refuses_to_overwrite(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png", "src")
    _touch(d, "stamped.a.stamped.dogs.x.png", "dst")
    with pytest.raises(FileExistsError) as exc:
        rename_to_path(d, "stamped.a.x.png", ["a", "dogs"])
    assert exc.value.args[0] == "stamped.a.stamped.dogs.x.png"
    with open(os.path.join(d, "stamped.a.stamped.dogs.x.png")) as f:
        assert f.read() == "dst"
    assert os.path.exists(os.path.join(d, "stamped.a.x.png"))


def test_move_subtree_moves_whole_subtree(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    renamed, skipped = move_subtree(d, os.listdir(d), ["a", "d"], ["a", "dogs"])
    assert skipped == []
    assert sorted(renamed) == [
        "stamped.a.stamped.dogs.stamped.p.v.png",
        "stamped.a.stamped.dogs.y.png",
        "stamped.a.stamped.dogs.z.png",
    ]
    assert "stamped.a.x.png" in os.listdir(d)
    assert "stamped.a.stamped.c.w.png" in os.listdir(d)


def test_move_subtree_root_rename(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    renamed, skipped = move_subtree(d, os.listdir(d), ["a"], ["animals"])
    assert skipped == [] and len(renamed) == 5
    assert not [n for n in os.listdir(d) if n.startswith("stamped.a.")]


def test_move_subtree_skips_collisions(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    _touch(d, "stamped.a.y.png")
    _touch(d, "stamped.b.x.png")
    renamed, skipped = move_subtree(d, os.listdir(d), ["a"], ["b"])
    assert renamed == ["stamped.b.y.png"]
    assert skipped == ["stamped.a.x.png"]


def test_move_subtree_requires_nonempty_path(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    before = sorted(os.listdir(d))
    with pytest.raises(ValueError):
        move_subtree(d, os.listdir(d), [], ["z"])
    assert sorted(os.listdir(d)) == before


def test_rename_to_path_rejects_invalid_segment(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    with pytest.raises(ValueError):
        rename_to_path(d, "stamped.a.x.png", ["a", "b.c"])
    with pytest.raises(ValueError):
        rename_to_path(d, "stamped.a.x.png", ["a/b"])
    assert os.listdir(d) == ["stamped.a.x.png"]


def test_move_subtree_rejects_invalid_segment(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    before = sorted(os.listdir(d))
    with pytest.raises(ValueError):
        move_subtree(d, os.listdir(d), ["a"], ["b.c"])
    assert sorted(os.listdir(d)) == before


def test_move_subtree_ignores_missing_and_non_regular_files(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    _touch(d, "stamped.a.y.png")
    os.mkdir(os.path.join(d, "stamped.a.sub"))
    listing = os.listdir(d) + ["stamped.a.ghost.png"]
    renamed, skipped = move_subtree(d, listing, ["a"], ["z"])
    assert sorted(renamed) == ["stamped.z.x.png", "stamped.z.y.png"]
    assert skipped == []
    assert "stamped.a.sub" in os.listdir(d)
    assert "stamped.z.sub" not in os.listdir(d)
    assert "stamped.a.ghost.png" not in os.listdir(d)
    assert "stamped.z.ghost.png" not in os.listdir(d)


def test_move_subtree_noop_when_segment_unchanged(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    before = sorted(os.listdir(d))
    renamed, skipped = move_subtree(d, os.listdir(d), ["a"], ["a"])
    assert (renamed, skipped) == ([], [])
    assert sorted(os.listdir(d)) == before


# Keep in lockstep with rankserver/tests/test_stamp_paths.py.
IDENTITY_VECTORS = [
    ("photo.png", "photo.png"),
    ("stamped.a.x.png", "stamped.a.x.png"),
    ("stamped.a.stamped.d.x.png", "stamped.a.x.png"),
    ("stamped.a.stamped.d.stamped.p.x.tar.gz", "stamped.a.x.tar.gz"),
    ("stamped..stamped.d.x.png", "stamped..x.png"),
    ("stamped.a.stamped.png", "stamped.a.stamped.png"),
]


@pytest.mark.parametrize("name,key", IDENTITY_VECTORS)
def test_identity_key(name, key):
    assert identity_key(name) == key


def test_rename_to_path_refuses_shared_identity_substamp(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    _touch(d, "stamped.a.stamped.c.x.png")
    before = sorted(os.listdir(d))
    with pytest.raises(IdentityConflictError) as exc:
        rename_to_path(d, "stamped.a.x.png", ["a", "d"])
    assert exc.value.args == ("stamped.a.stamped.d.x.png", "stamped.a.stamped.c.x.png")
    assert sorted(os.listdir(d)) == before


def test_rename_to_path_refuses_shared_identity_root_stamp(tmp_path):
    d = str(tmp_path)
    _touch(d, "x.png")
    _touch(d, "stamped.a.stamped.d.x.png")
    before = sorted(os.listdir(d))
    with pytest.raises(IdentityConflictError):
        rename_to_path(d, "x.png", ["a"])
    assert sorted(os.listdir(d)) == before


def test_rename_to_path_refuses_root_restamp_into_group_holding_same_base_deeper(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    _touch(d, "stamped.b.stamped.c.x.png")
    before = sorted(os.listdir(d))
    with pytest.raises(IdentityConflictError):
        rename_to_path(d, "stamped.a.x.png", ["b"])
    assert sorted(os.listdir(d)) == before


def test_rename_to_path_refuses_copy_within_same_root(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    before = sorted(os.listdir(d))
    with pytest.raises(IdentityConflictError):
        rename_to_path(d, "stamped.a.x.png", ["a", "d"], copy=True)
    assert sorted(os.listdir(d)) == before


def test_move_subtree_skips_identity_conflicts(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    _touch(d, "stamped.a.y.png")
    _touch(d, "stamped.b.stamped.c.x.png")
    renamed, skipped = move_subtree(d, os.listdir(d), ["a"], ["b"])
    assert renamed == ["stamped.b.y.png"]
    assert skipped == ["stamped.a.x.png"]


def test_move_subtree_reroots_under_a_different_path(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    renamed, skipped = move_subtree(d, os.listdir(d), ["a", "d"], ["x", "y"])
    assert skipped == []
    assert sorted(renamed) == [
        "stamped.x.stamped.y.stamped.p.v.png",
        "stamped.x.stamped.y.y.png",
        "stamped.x.stamped.y.z.png",
    ]
    assert "stamped.a.x.png" in os.listdir(d)


def test_move_subtree_into_its_own_descendant(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    _touch(d, "stamped.a.stamped.b.y.png")
    renamed, skipped = move_subtree(d, os.listdir(d), ["a"], ["a", "b"])
    assert skipped == []
    assert sorted(renamed) == ["stamped.a.stamped.b.stamped.b.y.png", "stamped.a.stamped.b.x.png"]


def test_move_subtree_requires_nonempty_target(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    with pytest.raises(ValueError):
        move_subtree(d, os.listdir(d), ["a"], [])
    assert os.listdir(d) == ["stamped.a.x.png"]


def test_rename_to_path_keeps_passed_index_current(tmp_path):
    d = str(tmp_path)
    _touch(d, "stamped.a.x.png")
    index = identity_index(os.listdir(d))
    rename_to_path(d, "stamped.a.x.png", ["a", "d"], index=index)
    assert index["stamped.a.x.png"] == {"stamped.a.stamped.d.x.png"}


def test_move_subtree_copy_keeps_originals(tmp_path):
    # Copying while keeping the same root stamp always self-conflicts on
    # identity_key (root + base is unchanged), so a copy is only identity-safe
    # at root depth -- which is also the only depth the app offers it at.
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    before = sorted(os.listdir(d))
    renamed, skipped = move_subtree(d, os.listdir(d), ["a"], ["animals"], copy=True)
    assert skipped == []
    assert len(renamed) == 5
    after = os.listdir(d)
    assert all(name in after for name in before)
    assert all(name in after for name in renamed)


def test_move_subtree_copy_within_same_root_skips_identity_conflicts(tmp_path):
    d = str(tmp_path)
    for name in LISTING:
        _touch(d, name)
    before = sorted(os.listdir(d))
    renamed, skipped = move_subtree(d, os.listdir(d), ["a", "d"], ["a", "dogs"], copy=True)
    assert renamed == []
    assert sorted(skipped) == [
        "stamped.a.stamped.d.stamped.p.v.png",
        "stamped.a.stamped.d.y.png",
        "stamped.a.stamped.d.z.png",
    ]
    assert sorted(os.listdir(d)) == before


def test_files_under_path_includes_substamps():
    assert sorted(files_under_path(LISTING, ["a", "d"])) == [
        "stamped.a.stamped.d.stamped.p.v.png",
        "stamped.a.stamped.d.y.png",
        "stamped.a.stamped.d.z.png",
    ]
    assert files_under_path(LISTING, ["b"]) == ["stamped.b.q.png"]
    assert files_under_path(LISTING, ["nope"]) == []


def test_delete_subtree_removes_only_the_subtree(tmp_path):
    for name in LISTING:
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "stamped.a.stamped.d.dir.png").mkdir()
    deleted, failed = delete_subtree(str(tmp_path), os.listdir(tmp_path) + ["stamped.a.gone.png"], ["a", "d"])
    assert deleted == [
        "stamped.a.stamped.d.stamped.p.v.png",
        "stamped.a.stamped.d.y.png",
        "stamped.a.stamped.d.z.png",
    ]
    assert failed == []
    assert sorted(os.listdir(tmp_path)) == sorted([
        "plain.png",
        "stamped.a.x.png",
        "stamped.a.stamped.c.w.png",
        "stamped.b.q.png",
        "stamped.a.stamped.d.dir.png",
    ])


def test_delete_subtree_rejects_empty_path(tmp_path):
    (tmp_path / "plain.png").write_bytes(b"x")
    with pytest.raises(ValueError):
        delete_subtree(str(tmp_path), ["plain.png"], [])
    assert (tmp_path / "plain.png").exists()


def test_stamp_tree_nests_with_descendant_counts():
    listing = [
        "photo.png",
        "stamped.a.x.png",
        "stamped.a.stamped.d.y.png",
        "stamped.a.stamped.d.stamped.p.z.png",
        "stamped.a.stamped.c.w.png",
        "stamped.b.v.png",
        "stamped..legacy.png",
        "stamped..stamped.q.legacy2.png",
        "stamped.e.stamped..u.png",
    ]
    tree = stamp_tree(listing)
    assert [(n["segment"], n["count"]) for n in tree] == [("a", 4), ("", 2), ("b", 1), ("e", 1)]
    a = tree[0]
    assert a["path"] == ["a"]
    assert [(n["segment"], n["count"], n["path"]) for n in a["children"]] == [
        ("d", 2, ["a", "d"]),
        ("c", 1, ["a", "c"]),
    ]
    assert a["children"][0]["children"] == [
        dict(segment="p", path=["a", "d", "p"], count=1, children=[]),
    ]
    # Empty segments aren't navigable: the legacy root stamp is a leaf and a
    # deeper empty segment counts toward its parent.
    assert tree[1]["children"] == []
    assert tree[3]["children"] == []
    assert stamp_tree(["photo.png"]) == []
