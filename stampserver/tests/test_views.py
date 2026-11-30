import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from views import ViewStore, validate_view_name, view_files


def _store(tmp_path):
    return ViewStore(str(tmp_path / 'state' / 'views.json'))


def test_view_files_unions_subtrees_once():
    listing = ['stamped.a.x.png', 'stamped.a.stamped.b.y.png', 'stamped.c.z.png', 'stamped.d.w.png', 'u.png']
    assert view_files(listing, [['a'], ['a', 'b'], ['c']]) == [
        'stamped.a.stamped.b.y.png', 'stamped.a.x.png', 'stamped.c.z.png',
    ]


def test_views_are_kept_per_directory(tmp_path):
    store = _store(tmp_path)
    one, two = tmp_path / 'one', tmp_path / 'two'
    one.mkdir(), two.mkdir()
    store.save(str(one), ' pets ', [['a', 'b'], ['c'], ['c']])
    assert store.all(str(one)) == {'pets': [['a', 'b'], ['c']]}
    assert store.all(str(two)) == {}


def test_save_rejects_bad_names_empty_selection_and_duplicates(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.save(str(tmp_path), 'a/b', [['a']])
    with pytest.raises(ValueError):
        store.save(str(tmp_path), 'v', [])
    store.save(str(tmp_path), 'v', [['a']])
    store.save(str(tmp_path), 'w', [['b']])
    with pytest.raises(ValueError):
        store.save(str(tmp_path), 'w', [['c']], original='v')
    assert store.all(str(tmp_path)) == {'v': [['a']], 'w': [['b']]}


def test_save_with_original_renames(tmp_path):
    store = _store(tmp_path)
    store.save(str(tmp_path), 'v', [['a']])
    store.save(str(tmp_path), 'renamed', [['b']], original='v')
    assert store.all(str(tmp_path)) == {'renamed': [['b']]}
    store.delete(str(tmp_path), 'renamed')
    assert store.all(str(tmp_path)) == {}


def test_move_prefix_follows_subtree_moves(tmp_path):
    store = _store(tmp_path)
    store.save(str(tmp_path), 'v', [['a'], ['a', 'b'], ['ab']])
    store.move_prefix(str(tmp_path), ['a'], ['x', 'y'])
    assert store.get(str(tmp_path), 'v') == [['x', 'y'], ['x', 'y', 'b'], ['ab']]
    store.move_prefix(str(tmp_path), ['ab'], ['z'], keep_old=True)
    assert store.get(str(tmp_path), 'v') == [['x', 'y'], ['x', 'y', 'b'], ['ab'], ['z']]


def test_validate_view_name():
    assert validate_view_name('  my view.1 ') == (True, 'my view.1')
    assert not validate_view_name('')[0]
    assert not validate_view_name('a/b')[0]
