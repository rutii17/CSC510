"""Sign-in, sessions, extraction and links (accounts are made by the admin; see test_admin.py)."""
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
    return TestClient(server.app)


@pytest.fixture
def signed_in(client):
    server.create_user(**GOOD)
    assert client.post("/api/login", json=GOOD).status_code == 200
    return client


# ---------- there is no self-registration and no email ----------

@pytest.mark.parametrize("path", ["/api/signup", "/api/register", "/api/config"])
def test_no_self_registration_endpoints_exist(client, path):
    assert client.post(path, json=GOOD).status_code in (404, 405)
    assert client.get(path).status_code in (404, 405)


def test_page_has_no_signup_or_email_field():
    html = (server.BASE / "static" / "index.html").read_text().lower()
    assert "create account" not in html and "type=\"email\"" not in html and "email" not in html


# ---------- password sign-in and sessions ----------

def test_login_starts_a_session(client):
    server.create_user(**GOOD)
    assert client.get("/api/me").status_code == 401
    assert client.post("/api/login", json=GOOD).status_code == 200
    assert client.get("/api/me").json() == {"username": "maria", "is_admin": False}


def test_login_works_with_any_capitalization_of_the_username(client):
    server.create_user(**GOOD)
    assert client.post("/api/login", json={**GOOD, "username": "MARIA"}).status_code == 200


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
    stolen = TestClient(server.app, cookies={"session": token})  # someone who kept the old cookie
    assert stolen.get("/api/me").status_code == 401


def test_expired_session_is_rejected(signed_in):
    with sqlite3.connect(server.DB_PATH) as conn:
        conn.execute("UPDATE sessions SET expires = 0")
    assert signed_in.get("/api/me").status_code == 401


def test_password_is_hashed_with_a_salt(client):
    server.create_user("alice", "password123")
    server.create_user("bobby", "password123")
    with sqlite3.connect(server.DB_PATH) as conn:
        rows = conn.execute("SELECT salt, password_hash FROM users ORDER BY id").fetchall()
    assert all(b"password123" not in stored for _, stored in rows)
    assert rows[0][1] != rows[1][1]                       # same password, different hashes
    assert rows[0][1] == server.hash_password("password123", rows[0][0])


def test_session_cookie_is_httponly(client):
    server.create_user(**GOOD)
    assert "httponly" in client.post("/api/login", json=GOOD).headers["set-cookie"].lower()


def test_repeated_failed_logins_are_blocked(signed_in):
    other = TestClient(server.app)
    codes = [other.post("/api/login", json={"username": "maria", "password": "wrong-pass1"}).status_code
             for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
    assert other.post("/api/login", json=GOOD).status_code == 429   # even the right password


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
