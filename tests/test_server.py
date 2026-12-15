import json
import sqlite3
import types

import pytest
from fastapi.testclient import TestClient

import server

RECIPE = {
    "title": "Pancakes", "servings": "4", "total_time": None,
    "ingredients": [{"name": "flour", "quantity": "2", "unit": "cup"},
                    {"name": "oil", "quantity": None, "unit": None}],
    "steps": [{"instruction": "Mix.", "time": None},
              {"instruction": "Cook.", "time": "3 minutes"}],
}
TRANSCRIPT = "today we are making pancakes " * 10
GOOD = {"username": "maria", "password": "password123"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "test.db"))
    server.init_db()
    server.failures.clear()
    monkeypatch.setattr(server, "_generate", lambda system, user: json.dumps(RECIPE))
    monkeypatch.setattr(server, "ALLOW_SIGNUP", True)
    return TestClient(server.app)


@pytest.fixture
def signed_in(client):
    assert client.post("/api/signup", json=GOOD).status_code == 200
    return client


# ---------- accounts ----------

def test_signup_signs_you_in(client):
    response = client.post("/api/signup", json=GOOD)
    assert response.status_code == 200
    assert client.get("/api/me").json() == {"username": "maria", "is_admin": False}


@pytest.mark.parametrize("username", ["ab", "has space", "bad!name", "x" * 31, ""])
def test_signup_rejects_bad_usernames(client, username):
    assert client.post("/api/signup", json={"username": username, "password": "password123"}).status_code == 400


def test_signup_rejects_short_password(client):
    assert client.post("/api/signup", json={"username": "maria", "password": "short"}).status_code == 400


def test_duplicate_username_is_rejected_ignoring_case(signed_in):
    other = TestClient(server.app)
    response = other.post("/api/signup", json={"username": "MARIA", "password": "password123"})
    assert response.status_code == 409


def test_login_works_with_any_capitalization(signed_in):
    other = TestClient(server.app)
    assert other.post("/api/login", json={"username": "Maria", "password": "password123"}).status_code == 200
    assert other.get("/api/me").status_code == 200


def test_wrong_password_and_unknown_user_look_the_same(signed_in):
    other = TestClient(server.app)
    wrong = other.post("/api/login", json={"username": "maria", "password": "nope-nope-1"})
    unknown = other.post("/api/login", json={"username": "ghost", "password": "nope-nope-1"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert other.get("/api/me").status_code == 401


def test_logout_ends_the_session_on_the_server(signed_in):
    token = signed_in.cookies.get("session")
    assert signed_in.post("/api/logout").status_code == 200
    assert signed_in.get("/api/me").status_code == 401
    # Even someone who kept the old cookie value is locked out.
    stolen = TestClient(server.app, cookies={"session": token})
    assert stolen.get("/api/me").status_code == 401


def test_expired_session_is_rejected(signed_in):
    with sqlite3.connect(server.DB_PATH) as conn:
        conn.execute("UPDATE sessions SET expires = 0")
    assert signed_in.get("/api/me").status_code == 401


def test_password_is_not_stored_in_plain_text(signed_in):
    with sqlite3.connect(server.DB_PATH) as conn:
        salt, stored = conn.execute("SELECT salt, password_hash FROM users").fetchone()
    assert b"password123" not in stored
    assert stored == server.hash_password("password123", salt)


def test_same_password_gets_different_hashes_for_different_users(client):
    client.post("/api/signup", json={"username": "alice", "password": "password123"})
    client.post("/api/signup", json={"username": "bobby", "password": "password123"})
    with sqlite3.connect(server.DB_PATH) as conn:
        hashes = [row[0] for row in conn.execute("SELECT password_hash FROM users")]
    assert hashes[0] != hashes[1]


def test_session_cookie_is_httponly(client):
    response = client.post("/api/signup", json=GOOD)
    assert "httponly" in response.headers["set-cookie"].lower()


def test_repeated_failed_logins_are_blocked(signed_in):
    other = TestClient(server.app)
    codes = [other.post("/api/login", json={"username": "maria", "password": "wrong-pass1"}).status_code
             for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
    # and even the right password is refused while blocked
    assert other.post("/api/login", json=GOOD).status_code == 429


# ---------- extraction ----------

def test_extract_requires_sign_in(client):
    assert client.post("/api/extract", json={"text": TRANSCRIPT}).status_code == 401


def test_extract_returns_text_and_json(signed_in):
    data = signed_in.post("/api/extract", json={"text": TRANSCRIPT}).json()
    assert data["json"]["title"] == "Pancakes"
    assert "- 2 cup flour" in data["text"] and "- oil" in data["text"]
    assert "2. Cook. (3 minutes)" in data["text"]


@pytest.mark.parametrize("text", ["", "   ", "too short"])
def test_extract_rejects_empty_or_short_input(signed_in, text):
    assert signed_in.post("/api/extract", json={"text": text}).status_code == 400


def test_extract_reports_unusable_model_output(signed_in, monkeypatch):
    monkeypatch.setattr(server, "_generate", lambda s, u: "I cannot help with that")
    assert signed_in.post("/api/extract", json={"text": TRANSCRIPT}).status_code == 502


# ---------- links ----------

def test_plain_text_is_not_treated_as_a_link():
    assert server.get_transcript("  just words  ") == "just words"


@pytest.mark.parametrize("link", ["https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=9",
                                  "https://youtu.be/dQw4w9WgXcQ?t=5",
                                  "https://www.youtube.com/shorts/dQw4w9WgXcQ"])
def test_youtube_links_fetch_captions(monkeypatch, link):
    asked = []

    class FakeApi:
        def fetch(self, video_id, languages):
            asked.append(video_id)
            return [types.SimpleNamespace(text="add"), types.SimpleNamespace(text="eggs")]

    monkeypatch.setattr("youtube_transcript_api.YouTubeTranscriptApi", FakeApi)
    assert server.get_transcript(link) == "add eggs"
    assert asked == ["dQw4w9WgXcQ"]


def test_missing_captions_give_a_friendly_error(monkeypatch):
    class BrokenApi:
        def fetch(self, *args, **kwargs):
            raise RuntimeError("no captions")

    monkeypatch.setattr("youtube_transcript_api.YouTubeTranscriptApi", BrokenApi)
    with pytest.raises(server.HTTPException) as error:
        server.get_transcript("https://youtu.be/dQw4w9WgXcQ")
    assert error.value.status_code == 400 and "Paste the transcript" in error.value.detail
