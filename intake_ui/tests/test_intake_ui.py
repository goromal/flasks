import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
import intake_ui


@pytest.fixture
def client(tmp_path):
    app = intake_ui.create_app(
        maildir=str(tmp_path / "mail"),
        categories_csv=str(tmp_path / "categories.csv"),
        draft_file=str(tmp_path / "state" / "draft.json"),
    )
    app.config["TESTING"] = True
    return app.test_client()


def _save(client, base_rev, **fields):
    return client.post("/draft", json={"base_rev": base_rev, **fields})


def test_empty_draft_starts_at_rev_zero(client):
    assert client.get("/draft").get_json() == {"rev": 0}


def test_draft_round_trips_all_fields(client):
    resp = _save(client, 0, msg="hello", prefix="P1", journal_date="", action=True)
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "rev": 1}
    assert client.get("/draft").get_json() == {
        "rev": 1,
        "msg": "hello",
        "prefix": "P1",
        "journal_date": "",
        "action": True,
    }


def test_unknown_fields_are_dropped(client):
    _save(client, 0, msg="hi", evil="x")
    assert "evil" not in client.get("/draft").get_json()


def test_stale_save_is_rejected_with_current_draft(client):
    _save(client, 0, msg="from browser A")
    _save(client, 1, msg="from browser A, more")
    resp = _save(client, 1, msg="from stale browser B")
    assert resp.status_code == 409
    assert resp.get_json()["draft"]["msg"] == "from browser A, more"
    assert client.get("/draft").get_json()["msg"] == "from browser A, more"


def test_save_requires_integer_base_rev(client):
    assert client.post("/draft", json={"msg": "x"}).status_code == 400
    assert client.post("/draft", json={"base_rev": "1"}).status_code == 400


def test_beacon_style_body_without_json_content_type(client):
    # navigator.sendBeacon may not get the Content-Type through.
    resp = client.post(
        "/draft", data='{"base_rev": 0, "msg": "closing"}', content_type="text/plain"
    )
    assert resp.status_code == 200
    assert client.get("/draft").get_json()["msg"] == "closing"


def test_submit_clears_draft_and_bumps_rev(client, tmp_path):
    _save(client, 0, msg="send me")
    resp = client.post("/submit", json={"text": "send me"})
    assert resp.get_json() == {"ok": True, "rev": 2, "draft_cleared": True}
    assert client.get("/draft").get_json() == {"rev": 2}
    assert len(list((tmp_path / "mail" / "new").iterdir())) == 1
    # A save still based on the pre-submit draft can't resurrect it.
    assert _save(client, 1, msg="send me").status_code == 409


def test_failed_submit_keeps_draft(client):
    _save(client, 0, msg="keep me")
    assert client.post("/submit", json={"text": "  "}).status_code == 400
    assert client.get("/draft").get_json()["msg"] == "keep me"


def test_corrupt_draft_file_reads_as_empty(client, tmp_path):
    path = tmp_path / "state" / "draft.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert client.get("/draft").get_json() == {"rev": 0}
