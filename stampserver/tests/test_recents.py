import json

import recents
from test_stamp_form import _server


def _stamp(module, tmp_path, name, **form):
    (tmp_path / name).write_bytes(b'x')
    module.stampserver.filedeck = name
    module.stampserver.filelist = [(name, 'PNG')]
    with module.app.test_request_context('/', method='POST', data=form):
        module._handle_stamp_post()
        return module.flask.get_flashed_messages()


def test_top_picks_most_used_then_latest_and_sorts_by_name(tmp_path):
    for stamp in ['z', 'z', 'old', 'b', 'a', 'c']:
        recents.record(tmp_path, [stamp])
    assert recents.top(tmp_path) == [['a'], ['b'], ['c'], ['z']]


def test_history_is_bounded(tmp_path):
    for _ in range(recents.HISTORY):
        recents.record(tmp_path, ['old'])
    for _ in range(recents.HISTORY):
        recents.record(tmp_path, ['new'])
    assert recents.top(tmp_path) == [['new']]


def test_malformed_history_is_ignored(tmp_path):
    for text in ('{', '{}', '[1, [], [2]]'):
        (tmp_path / recents.RECENTS_FILE).write_text(text)
        assert recents.top(tmp_path) == []


def test_move_prefix_follows_rename(tmp_path):
    recents.record(tmp_path, ['dgos', 'big'])
    recents.move_prefix(tmp_path, ['dgos'], ['dogs'])
    assert recents.top(tmp_path) == [['dogs', 'big']]


def test_stamping_records_only_in_the_media_directory(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    assert _stamp(module, tmp_path, 'a.png', text='foo') == []
    _stamp(module, tmp_path, 'b.png', text='foo/bar', path_mode='absolute')
    assert json.loads((tmp_path / recents.RECENTS_FILE).read_text()) == [['foo'], ['foo', 'bar']]
    assert not (tmp_path / '.state').exists()


def test_failed_and_blank_stamps_are_not_recorded(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / 'stamped.foo.a.png').write_bytes(b'x')
    assert 'already exists' in _stamp(module, tmp_path, 'a.png', text='foo')[0]
    _stamp(module, tmp_path, 'b.png', text='')
    _stamp(module, tmp_path, 'c.png', text='no.dots')
    assert not (tmp_path / recents.RECENTS_FILE).exists()


def test_unwritable_history_keeps_the_stamp(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / recents.RECENTS_FILE).mkdir()
    messages = _stamp(module, tmp_path, 'a.png', text='foo')
    assert (tmp_path / 'stamped.foo.a.png').exists()
    assert messages[0].startswith('Stamped, but')


def test_history_is_not_served(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    recents.record(tmp_path, ['foo'])
    (tmp_path / 'ok.png').write_bytes(b'x')
    client = module.app.test_client()
    assert client.get('/ok.png').status_code == 200
    for url in ('/.stamp_recents.json', '/%2Estamp_recents.json', '/x/../.stamp_recents.json', '/.stamp_recents.json/'):
        assert client.get(url).status_code == 404
