import importlib.util
import json
import os
import sys

from PIL import Image


def _server(monkeypatch, tmp_path):
    secrets = tmp_path / 'secrets.json'
    secrets.write_text(json.dumps({
        'username': 'test',
        'secret_key': 'test-secret',
        'password_hash': 'test-hash',
    }))
    monkeypatch.setattr(sys, 'argv', [
        'stampserver', '--secrets-file', str(secrets), '--data-dir', str(tmp_path),
        '--state-dir', str(tmp_path / '.state'),
    ])
    path = os.path.join(os.path.dirname(__file__), '..', 'stampserver.py')
    spec = importlib.util.spec_from_file_location('stampserver_form_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_blank_restamp_with_keep_original_duplicates(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    source = tmp_path / 'stamped.foo.photo.png'
    Image.new('RGB', (10, 10), 'red').save(source)
    module.stampserver.filedeck = source.name
    module.stampserver.filelist = [(source.name, 'PNG')]

    with module.app.test_request_context('/restamp/foo', method='POST', data={
        'action': 'restamp', 'text': '', 'preserve_originals': 'on',
    }):
        module._handle_restamp_post(['foo'])

    assert source.exists()
    assert (tmp_path / 'stamped.foo.photo_copy.png').exists()
    assert module.stampserver.filelist == [(source.name, 'PNG')]


def test_autoplay_blank_restamp_still_skips(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    source = tmp_path / 'stamped.foo.photo.png'
    Image.new('RGB', (10, 10), 'red').save(source)
    module.stampserver.filedeck = source.name
    module.stampserver.filelist = [(source.name, 'PNG')]

    with module.app.test_request_context('/restamp/foo', method='POST', data={
        'text': '', 'preserve_originals': 'on',
    }):
        module._handle_restamp_post(['foo'])

    assert source.exists()
    assert sorted(path.name for path in tmp_path.glob('*.png')) == [source.name]
    assert module.stampserver.filelist == []


def _delete(module, stamp, confirm):
    token = module.stamp_token(stamp.split('/'))
    with module.app.test_request_context('/delete-stamp/' + token, method='POST', data={'confirm': confirm}):
        response = module.delete_stamp.__wrapped__(token)
        return response, module.flask.get_flashed_messages()


def test_delete_stamp_requires_exact_confirmation(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    target = tmp_path / 'stamped.foo.photo.png'
    target.write_bytes(b'x')

    response, messages = _delete(module, 'foo', 'fo')

    assert target.exists()
    assert response.location.endswith('/restamp/' + module.stamp_token(['foo']))
    assert 'nothing was deleted' in messages[0]


def test_delete_stamp_removes_subtree_and_keeps_others(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    for name in ('stamped.foo.a.png', 'stamped.foo.stamped.bar.b.mp4',
                 'stamped.foobar.c.png', 'stamped.baz.d.png', 'e.png'):
        (tmp_path / name).write_bytes(b'x')
    module.stampserver.filelist = [('stamped.foo.a.png', 'PNG')]

    response, messages = _delete(module, 'foo', ' foo ')

    assert sorted(p.name for p in tmp_path.iterdir() if p.name != 'secrets.json') == [
        'e.png', 'stamped.baz.d.png', 'stamped.foobar.c.png',
    ]
    assert response.location == '/'
    assert 'Deleted 2 file(s)' in messages[0]
    assert module.stampserver.filelist == []


def test_delete_substamp_redirects_to_parent(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / 'stamped.foo.stamped.bar.b.png').write_bytes(b'x')
    (tmp_path / 'stamped.foo.a.png').write_bytes(b'x')

    response, _ = _delete(module, 'foo/bar', 'foo/bar')

    assert not (tmp_path / 'stamped.foo.stamped.bar.b.png').exists()
    assert (tmp_path / 'stamped.foo.a.png').exists()
    assert response.location.endswith('/restamp/' + module.stamp_token(['foo']))


CROP_EDITS = json.dumps([{'type': 'crop', 'x': 0, 'y': 0, 'width': 5, 'height': 5}])


def test_edit_with_keep_original_queues_and_stays_on_file(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    source = tmp_path / 'stamped.foo.photo.png'
    Image.new('RGB', (10, 10), 'red').save(source)
    module.stampserver.filedeck = source.name
    module.stampserver.filelist = [(source.name, 'PNG')]

    with module.app.test_request_context('/restamp/foo', method='POST', data={
        'action': 'restamp', 'text': '', 'preserve_originals': 'on', 'edits': CROP_EDITS,
    }):
        module._handle_restamp_post(['foo'])
        assert module.flask.g.keep_original

    assert module.stampserver.filelist == [(source.name, 'PNG')]
    assert [job['status'] for job in module.edit_jobs.snapshot()] == ['queued']
    module.edit_jobs.run_pending()
    assert Image.open(tmp_path / 'stamped.foo.photo_edited.png').size == (5, 5)
    assert Image.open(source).size == (10, 10)


def test_edit_replacing_original_queues_and_leaves_deck(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    source = tmp_path / 'photo.png'
    Image.new('RGB', (10, 10), 'red').save(source)
    module.stampserver.filedeck = source.name
    module.stampserver.filelist = [(source.name, 'PNG')]

    with module.app.test_request_context('/', method='POST', data={'text': '', 'edits': CROP_EDITS}):
        module._handle_stamp_post()

    assert module.stampserver.filelist == []
    assert not source.exists()
    module.edit_jobs.run_pending()
    assert Image.open(source).size == (5, 5)



def _current(module, tmp_path, name):
    Image.new('RGB', (10, 10), 'red').save(tmp_path / name)
    module.stampserver.filedeck = name
    module.stampserver.filelist = [(name, 'PNG')]


def test_absolute_pick_restamps_whole_path(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.stamped.bar.photo.png')

    with module.app.test_request_context('/restamp/foo/bar', method='POST', data={
        'action': 'restamp', 'text': ' cats / tabby ', 'path_mode': 'absolute',
    }):
        module._handle_restamp_post(['foo', 'bar'])
        assert module.flask.get_flashed_messages() == []

    assert (tmp_path / 'stamped.cats.stamped.tabby.photo.png').exists()
    assert module.stampserver.filelist == []


def test_slash_is_rejected_without_absolute_mode(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.photo.png')

    with module.app.test_request_context('/restamp/foo', method='POST', data={
        'action': 'restamp', 'text': 'cats/tabby',
    }):
        module._handle_restamp_post(['foo'])
        assert 'slash' in module.flask.get_flashed_messages()[0]

    assert (tmp_path / 'stamped.foo.photo.png').exists()


def test_absolute_substamp_is_refused(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.photo.png')

    with module.app.test_request_context('/restamp/foo', method='POST', data={
        'action': 'substamp', 'text': 'cats/tabby', 'path_mode': 'absolute',
    }):
        module._handle_restamp_post(['foo'])
        assert 'single name' in module.flask.get_flashed_messages()[0]

    assert (tmp_path / 'stamped.foo.photo.png').exists()


def test_absolute_restamp_all_moves_subtree_and_views(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.a.png')
    (tmp_path / 'stamped.foo.stamped.bar.b.png').write_bytes(b'x')
    module.view_store.save(str(tmp_path), 'v', [['foo', 'bar']])

    with module.app.test_request_context('/restamp/foo', method='POST', data={
        'action': 'restamp', 'text': 'x/y', 'path_mode': 'absolute', 'apply_all': 'on',
    }):
        module._handle_restamp_post(['foo'])

    assert (tmp_path / 'stamped.x.stamped.y.a.png').exists()
    assert (tmp_path / 'stamped.x.stamped.y.stamped.bar.b.png').exists()
    assert module.view_store.get(str(tmp_path), 'v') == [['x', 'y', 'bar']]


def test_absolute_pick_on_root_page_stamps_full_path(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'photo.png')

    with module.app.test_request_context('/', method='POST', data={'text': 'a/b', 'path_mode': 'absolute'}):
        module._handle_stamp_post()

    assert (tmp_path / 'stamped.a.stamped.b.photo.png').exists()


def test_view_restamp_acts_on_files_own_stamp_and_ignores_apply_all(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.stamped.bar.photo.png')
    (tmp_path / 'stamped.foo.stamped.bar.other.png').write_bytes(b'x')

    with module.app.test_request_context('/view/v', method='POST', data={
        'action': 'restamp', 'text': 'baz', 'apply_all': 'on',
    }):
        module._handle_restamp_post(['foo', 'bar'], in_view=True)

    assert (tmp_path / 'stamped.foo.stamped.baz.photo.png').exists()
    assert (tmp_path / 'stamped.foo.stamped.bar.other.png').exists()


def _client(module, monkeypatch):
    # The package build copies the templates into templates/; tests render
    # them straight from the source directory.
    module.app.template_folder = os.path.join(os.path.dirname(__file__), '..')
    module.app.config['WTF_CSRF_ENABLED'] = False
    module.app.register_blueprint(module.bp)
    module.login_manager.init_app(module.app)
    monkeypatch.setattr(module.User, 'check_password', lambda self, password: True)
    client = module.app.test_client()
    client.post('/login', data={'username': 'test', 'password': 'x'})
    return client


def test_login_starts_with_an_empty_job_list(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.photo.png')
    module.edit_jobs.submit(str(tmp_path), 'stamped.foo.photo.png', ['foo'], json.loads(CROP_EDITS), True)
    (tmp_path / 'other.png').write_bytes(b'x')
    Image.new('RGB', (10, 10), 'red').save(tmp_path / 'other.png')
    module.edit_jobs.submit(str(tmp_path), 'other.png', [], json.loads(CROP_EDITS), True)
    module.edit_jobs.run_pending()
    # One job finished and one still queued from the earlier session.
    module.edit_jobs.submit(str(tmp_path), 'stamped.foo.photo.png', ['foo'], json.loads(CROP_EDITS), True)

    client = _client(module, monkeypatch)

    assert client.get('/api/jobs').get_json() == {'jobs': []}
    assert [job['status'] for job in module.edit_jobs.snapshot()] == ['queued']


def test_pages_render_picker_and_views(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    for name in ('u.png', 'stamped.foo.a.png', 'stamped.foo.stamped.bar.b.png', 'stamped.baz.c.png'):
        Image.new('RGB', (10, 10), 'red').save(tmp_path / name)
    client = _client(module, monkeypatch)

    page = client.get('/').get_data(as_text=True)
    assert 'id="stampPicker"' in page and 'Restamp Views' in page and '"foo/bar"' in page

    response = client.post('/views/save', data={'name': 'mix', 'paths': ['foo/bar', 'baz', 'bad.path']})
    assert response.location.endswith('/view/mix')
    assert module.view_store.get(str(tmp_path), 'mix') == [['foo', 'bar'], ['baz']]

    page = client.get('/view/mix').get_data(as_text=True)
    assert 'View: mix' in page and '2 file(s)' in page
    assert 'name="file_stamp"' in page and 'id="apply_all"' not in page

    assert 'id="stampPicker"' in client.get('/restamp/foo', follow_redirects=True).get_data(as_text=True)

    client.post('/views/delete', data={'original': 'mix', 'name': 'edited'})
    assert module.view_store.all(str(tmp_path)) == {}
    assert client.get('/view/mix').status_code == 302


def test_view_post_for_a_file_outside_the_view_is_refused(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    _current(module, tmp_path, 'stamped.foo.photo.png')
    module.view_store.save(str(tmp_path), 'v', [['baz']])
    client = _client(module, monkeypatch)

    client.post('/view/v', data={'action': 'restamp', 'text': 'q', 'file_stamp': 'foo'})

    assert (tmp_path / 'stamped.foo.photo.png').exists()


def test_restamp_urls_hide_the_stamp_path(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / 'stamped.secret.stamped.inner.a.png').write_bytes(b'x')
    client = _client(module, monkeypatch)
    token = module.stamp_token(['secret', 'inner'])

    page = client.get('/restamp/' + token).get_data(as_text=True)

    assert len(token) == 16 and 'secret' not in token
    assert 'href="/restamp/secret' not in page
    assert 'action="/restamp/' + token + '"' in page
    assert 'action="/delete-stamp/' + token + '"' in page


def test_stamp_token_depends_on_the_secret_key(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    token = module.stamp_token(['foo'])
    monkeypatch.setattr(module.app, 'secret_key', b'other-secret')

    assert module.stamp_token(['foo']) != token


def test_legacy_restamp_url_redirects_to_its_token(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / 'stamped.foo.stamped.bar.a.png').write_bytes(b'x')
    client = _client(module, monkeypatch)

    response = client.get('/restamp/foo/bar')

    assert response.status_code == 302
    assert response.location.endswith('/restamp/' + module.stamp_token(['foo', 'bar']))


def test_unknown_restamp_token_redirects_to_index(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / 'stamped.foo.a.png').write_bytes(b'x')
    client = _client(module, monkeypatch)

    response = client.get('/restamp/' + module.stamp_token(['gone']))

    assert response.status_code == 302 and response.location == '/'
    assert client.get('/restamp/gone').location == '/'


def test_restamping_the_last_file_redirects_to_surviving_ancestor(monkeypatch, tmp_path):
    module = _server(monkeypatch, tmp_path)
    (tmp_path / 'stamped.foo.a.png').write_bytes(b'x')
    (tmp_path / 'stamped.foo.stamped.bar.b.png').write_bytes(b'x')
    client = _client(module, monkeypatch)
    token = module.stamp_token(['foo', 'bar'])
    client.get('/restamp/' + token)

    response = client.post('/restamp/' + token, data={'action': 'restamp', 'text': 'baz'})

    assert (tmp_path / 'stamped.foo.stamped.baz.b.png').exists()
    assert response.status_code == 302
    assert response.location.endswith('/restamp/' + module.stamp_token(['foo']))
    assert client.get('/restamp/' + token).location == '/'
