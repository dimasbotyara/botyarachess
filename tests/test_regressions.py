from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import chess
import pytest
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from botyarachess import create_app
from botyarachess.ai import opponent, providers
from botyarachess.ai.prompts import resolve_move
from botyarachess.config import Config
from botyarachess.engine import review
from botyarachess.extensions import db, socketio
from botyarachess.games import events, manager, service
from botyarachess.models import ChatMessage, Game, User, utcnow


@pytest.fixture()
def app():
    class TestConfig(Config):
        TESTING = True
        WTF_CSRF_ENABLED = False
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        SECRET_KEY = "test-secret"

    application = create_app(TestConfig)
    yield application
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


def register(client, username: str) -> None:
    response = client.post("/register", data={
        "username": username,
        "password": "secret123",
        "confirm": "secret123",
    })
    assert response.status_code == 302


def test_san_moves_keep_case_and_castling() -> None:
    board = chess.Board()
    assert resolve_move(board, "Nf3") == chess.Move.from_uci("g1f3")

    for uci in ("e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "g8f6"):
        board.push_uci(uci)
    assert resolve_move(board, "O-O") == chess.Move.from_uci("e1g1")
    assert resolve_move(board, "0-0") == chess.Move.from_uci("e1g1")


def test_zero_temperature_and_configured_timeout() -> None:
    flask_app = Flask(__name__)
    flask_app.config["AI_REQUEST_TIMEOUT"] = 7
    cfg = {
        "provider": "openai",
        "base_url": "http://provider.invalid/v1",
        "model": "test-model",
        "temperature": 0,
    }
    response = {"choices": [{"message": {"content": "MOVE: e2e4"}}]}
    with flask_app.app_context(), patch.object(providers, "_post", return_value=response) as post:
        providers.call_llm(cfg, "system", "user")
    assert post.call_args.kwargs["json_body"]["temperature"] == 0.0
    assert post.call_args.kwargs["timeout"] == 7.0


def test_malformed_provider_content_is_reported() -> None:
    flask_app = Flask(__name__)
    cfg = {
        "provider": "openai", "base_url": "http://provider.invalid/v1",
        "model": "test-model", "temperature": 0.7,
    }
    response = {"choices": [{"message": {"content": ["not text"]}}]}
    with flask_app.app_context(), patch.object(providers, "_post", return_value=response):
        with pytest.raises(providers.AIProviderError, match="bad-response"):
            providers.call_llm(cfg, "system", "user")


def test_provider_failure_does_not_make_a_random_move() -> None:
    user = User(id=1, username="player", locale="en")
    user.ai_json = json.dumps({"provider": "compat", "model": "saved-model"})
    game = Game(
        mode="ai", white_id=1, black_id=None, ai_side="black",
        ai_provider="compat", ai_model="game-model", ai_chat_enabled=True,
    )
    game.white = user

    with patch.object(providers, "call_llm", side_effect=providers.AIProviderError("down")), \
            patch.object(opponent, "random_legal_uci", side_effect=AssertionError("fallback used")):
        result = opponent.make_ai_move(game, chess.Board(), None)

    assert result.move is None
    assert result.used_fallback is False
    assert result.error_key == "ai.provider_error"


def test_ai_chat_setting_is_stored_per_game(app, client) -> None:
    register(client, "chatowner")
    response = client.post("/api/games/ai", json={"color": "white", "chat_enabled": False})
    assert response.status_code == 200
    game_id = response.get_json()["game_id"]

    page = client.get(f"/game/{game_id}")
    match = re.search(r"data-state='([^']*)'", page.get_data(as_text=True))
    assert match is not None
    state = json.loads(html.unescape(match.group(1)))
    assert state["ai_chat_enabled"] is False
    assert state["ai"]["chat_enabled"] is False
    assert client.get(f"/api/games/{game_id}").get_json()["ai_chat_enabled"] is False


def test_disabled_ai_chat_does_not_send_player_message(app, client) -> None:
    register(client, "quietowner")
    assert client.post("/api/settings/ai", json={
        "provider": "compat", "base_url": "http://provider.invalid/v1", "model": "m",
    }).status_code == 200
    game_id = client.post("/api/games/ai", json={
        "color": "white", "chat_enabled": False,
    }).get_json()["game_id"]
    result = opponent.AIResult()
    result.move = chess.Move.from_uci("e7e5")

    with patch("botyarachess.routes.api.opponent.make_ai_move", return_value=result) as make_move:
        response = client.post(f"/api/games/{game_id}/move", json={
            "uci": "e2e4", "message": "do not send this",
        })
    assert response.status_code == 200
    assert make_move.call_args.args[2] is None
    assert client.get(f"/api/games/{game_id}").get_json()["chat"] == []


def test_provider_error_keeps_turn_and_is_visible(app, client) -> None:
    register(client, "providerowner")
    assert client.post("/api/settings/ai", json={
        "provider": "compat", "base_url": "http://provider.invalid/v1", "model": "m",
    }).status_code == 200
    game_id = client.post("/api/games/ai", json={"color": "white"}).get_json()["game_id"]
    result = opponent.AIResult()
    result.chat = "ai.provider_error|network: ConnectionError"
    result.chat_kind = "key"
    result.error_key = "ai.provider_error"

    with patch("botyarachess.routes.api.opponent.make_ai_move", return_value=result):
        response = client.post(f"/api/games/{game_id}/move", json={
            "uci": "e2e4", "message": "hello",
        })
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ai_failed"] is True
    assert len(payload["moves"]) == 1
    assert payload["chat"][-1]["text"] == result.chat
    assert payload["chat"][-1]["user_id"] is None

    # The error row must survive request teardown, not just appear in the
    # response built from the still-open SQLAlchemy session.
    stored = client.get(f"/api/games/{game_id}").get_json()
    assert stored["chat"][-1]["text"] == result.chat
    assert stored["chat"][-1]["kind"] == "key"


def test_chat_payload_preserves_player_identity(app) -> None:
    with app.app_context():
        white = User(username="white", locale="en")
        black = User(username="black", locale="en")
        white.set_password("secret123")
        black.set_password("secret123")
        db.session.add_all([white, black])
        db.session.commit()
        game = Game(mode="online", white_id=white.id, black_id=black.id)
        db.session.add(game)
        db.session.commit()
        db.session.add_all([
            ChatMessage(game_id=game.id, sender="player", user_id=white.id, text="one"),
            ChatMessage(game_id=game.id, sender="player", user_id=black.id, text="two"),
        ])
        db.session.commit()

        payload = service.state_payload(game, include_chat=True)
        assert [message["user_id"] for message in payload["chat"]] == [white.id, black.id]


def test_online_chat_is_not_leaked_to_spectators(app) -> None:
    alice = app.test_client()
    bob = app.test_client()
    spectator = app.test_client()
    for client, username in ((alice, "chatalice"), (bob, "chatbob"),
                             (spectator, "chatspectator")):
        register(client, username)

    with app.app_context():
        white = User.query.filter_by(username="chatalice").one()
        black = User.query.filter_by(username="chatbob").one()
        game = Game(mode="online", white_id=white.id, black_id=black.id)
        db.session.add(game)
        db.session.commit()
        game_id = game.id
        room = manager.Room(
            game_id=game_id, code="CHAT01", tc_key="none", rated=False,
            white=manager.Seat(white.id, white.username, white.rating),
            black=manager.Seat(black.id, black.username, black.rating),
        )
        manager.LOBBY.rooms[game_id] = room

    alice_socket = socketio.test_client(app, flask_test_client=alice)
    bob_socket = socketio.test_client(app, flask_test_client=bob)
    spectator_socket = socketio.test_client(app, flask_test_client=spectator)
    sockets = (alice_socket, bob_socket, spectator_socket)
    try:
        for socket_client in sockets:
            socket_client.emit("game:join", {"game_id": game_id})
        alice_socket.emit("game:chat", {"game_id": game_id, "text": "private"})

        received = [client.get_received() for client in sockets]
        chat_events = [
            [event for event in frames if event["name"] == "game:chat"]
            for frames in received
        ]
        assert len(chat_events[0]) == 1
        assert len(chat_events[1]) == 1
        assert chat_events[2] == []
    finally:
        room.finished = True
        for socket_client in sockets:
            if socket_client.is_connected():
                socket_client.disconnect()
        manager.LOBBY.drop_room(game_id)


def test_review_status_is_only_available_to_players(app) -> None:
    alice = app.test_client()
    bob = app.test_client()
    spectator = app.test_client()
    register(alice, "alice")
    register(bob, "bob")
    register(spectator, "spectator")
    with app.app_context():
        alice_user = User.query.filter_by(username="alice").one()
        bob_user = User.query.filter_by(username="bob").one()
        game = Game(
            mode="online", white_id=alice_user.id, black_id=bob_user.id,
            result="1-0", termination="resign", finished_at=utcnow(),
        )
        db.session.add(game)
        db.session.commit()
        game_id = game.id
        review._JOBS["test-job"] = {
            "job_id": "test-job", "game_id": game_id, "speed": "fast",
            "progress": 100, "done": True, "error": None, "finished_at": None,
        }
    try:
        assert alice.get("/api/review/status/test-job").status_code == 200
        assert bob.get("/api/review/status/test-job").status_code == 200
        assert spectator.get("/api/review/status/test-job").status_code == 403
    finally:
        review._JOBS.pop("test-job", None)


def test_clock_settlement_and_matchmaking_rules(monkeypatch) -> None:
    room = manager.Room(
        game_id=1, code="ABC123", tc_key="1+0", rated=True,
        white=manager.Seat(1, "one", 1200),
        black=manager.Seat(2, "two", 1200),
        white_ms=60_000, black_ms=60_000, last_tick=100.0,
    )
    monkeypatch.setattr(manager.time, "monotonic", lambda: 102.0)
    manager.settle_clocks(room)
    assert room.white_ms == 58_000
    assert room.black_ms == 60_000
    room.finished = True
    payload = manager.clocks_payload(room)
    assert payload["running"] is None
    assert payload["white"] == 58_000

    lobby = manager.Lobby()
    first = manager.QueueEntry("s1", 1, "one", 1200, "5+0", True)
    second = manager.QueueEntry("s2", 2, "two", 1200, "5+0", False)
    assert lobby.queue_add(first) is None
    assert lobby.queue_add(second) is None
    third = manager.QueueEntry("s3", 3, "three", 1200, "5+0", True)
    assert lobby.queue_add(third).user_id == 1

    creator = SimpleNamespace(id=9, username="nine", rating=1200)
    challenge = lobby.create_challenge(creator, "5+0", False)
    assert lobby.take_challenge(challenge.code, exclude_user_id=9) is None
    assert lobby.take_challenge(challenge.code, exclude_user_id=10).user_id == 9


def test_background_finish_has_an_app_context(app) -> None:
    with app.app_context():
        white = User(username="bgwhite", locale="en")
        black = User(username="bgblack", locale="en")
        white.set_password("secret123")
        black.set_password("secret123")
        db.session.add_all([white, black])
        db.session.commit()
        game = Game(mode="online", white_id=white.id, black_id=black.id)
        db.session.add(game)
        db.session.commit()
        game_id = game.id
        room = manager.Room(
            game_id=game_id, code="BG123", tc_key="none", rated=False,
            white=manager.Seat(white.id, white.username, white.rating),
            black=manager.Seat(black.id, black.username, black.rating),
        )

    # This is deliberately called without an surrounding app context, as the
    # flag watcher and reconnect-forfeit daemon threads do.
    events._finish_in_app_context(app, room, "white", "timeout")
    with app.app_context():
        finished = db.session.get(Game, game_id)
        assert finished.result == "0-1"
        assert finished.termination == "timeout"
        assert room.finished is True


def test_checkmate_flags_are_reported(app, client) -> None:
    register(client, "mateowner")
    game_id = client.post("/api/games/hotseat").get_json()["game_id"]
    final = None
    for uci in ("e2e4", "e7e5", "d1h5", "b8c6", "f1c4", "g8f6", "h5f7"):
        response = client.post(f"/api/games/{game_id}/move", json={"uci": uci})
        assert response.status_code == 200
        final = response.get_json()
    assert final["flags"]["checkmate"] is True
    assert final["flags"]["game_over"] is True


def test_unicode_export_has_a_valid_content_disposition(app, client) -> None:
    register(client, "Иван")
    response = client.get("/api/export")
    assert response.status_code == 200
    disposition = response.headers["Content-Disposition"]
    assert "filename*=UTF-8''" in disposition
    assert "%D0%98" in disposition


def test_move_response_board_matches_the_ai_reply(app, client) -> None:
    """The AI's move must be reflected in fen/turn/check, not just the move list.

    Regression: the response was built from the board *before* the AI turn,
    so the client froze on "AI is thinking…" and the AI's reply only appeared
    after a manual page reload.
    """
    register(client, "aiboardowner")
    assert client.post("/api/settings/ai", json={
        "provider": "compat", "base_url": "http://provider.invalid/v1", "model": "m",
    }).status_code == 200
    game_id = client.post("/api/games/ai", json={"color": "white"}).get_json()["game_id"]

    def fake_llm(cfg, system, user):
        return "MOVE: e7e5\nCHAT: hello"

    with patch.object(providers, "call_llm", side_effect=fake_llm):
        response = client.post(f"/api/games/{game_id}/move", json={"uci": "e2e4"})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ai_move"]["uci"] == "e7e5"

    # fen must match the full move list (e4 + the AI's e5), and it must be
    # the human's turn again.
    board = chess.Board(payload["fen"])
    replay = chess.Board()
    for move in payload["moves"]:
        replay.push_uci(move["uci"])
    assert board.fen() == replay.fen()
    assert payload["turn"] == "white"
    assert payload["last_move"] == "e7e5"


def test_engine_path_environment_variables_are_honoured(monkeypatch) -> None:
    """STOCKFISH_PATH / GNUCHESS_PATH from the environment must be used first.

    Regression: README and the config docstring document env-var overrides,
    but open_engine() only looked at the Config class and PATH.
    """
    with patch.object(review, "_try_open",
                      side_effect=lambda path, protocol: (object(), protocol)) as opener:
        monkeypatch.setenv("STOCKFISH_PATH", "/opt/engines/sf-custom")
        opened = review.open_engine()
        assert opened is not None
        assert opened[1] == "stockfish"
        assert opener.call_args.args[0] == "/opt/engines/sf-custom"

    # A GNUCHESS_PATH env var wins over the PATH lookup for gnuchess.
    with patch.object(review, "_try_open",
                      side_effect=lambda path, protocol: (object(), protocol)) as opener, \
            patch.object(review.shutil, "which", return_value=None):
        monkeypatch.delenv("STOCKFISH_PATH", raising=False)
        monkeypatch.setenv("GNUCHESS_PATH", "/opt/engines/gnuchess-custom")
        opened = review.open_engine()
        assert opened is not None
        assert opened[1] == "gnuchess"
        assert opener.call_args.args[0] == "/opt/engines/gnuchess-custom"
