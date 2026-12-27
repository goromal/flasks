import importlib
import sys

import flask
import pytest


@pytest.fixture
def quiz(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["la_quiz_web", "--db-path", str(tmp_path / "quiz.db"),
                                      "--maps-dir", str(tmp_path)])
    sys.modules.pop("la_quiz_web", None)
    yield importlib.import_module("la_quiz_web")
    sys.modules.pop("la_quiz_web", None)


def old_cookie(secret_key):
    app = flask.Flask("old")
    app.secret_key = secret_key
    return app.session_interface.get_signing_serializer(app).dumps({"player": "abc"})


def player_for(quiz, **cookies):
    header = "; ".join(f"{k}={v}" for k, v in cookies.items())
    with quiz.app.test_request_context("/", headers={"Cookie": header}):
        return quiz.player_id()


def test_player_carries_over_from_the_old_cookie(quiz):
    assert player_for(quiz, session=old_cookie(quiz.app.secret_key)) == "abc"


def test_another_apps_cookie_is_ignored(quiz):
    assert player_for(quiz, session=old_cookie(b"other")) != "abc"


def test_no_cookie_gets_a_new_player(quiz):
    assert len(player_for(quiz)) == 32
