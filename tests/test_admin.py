"""Administrator, admin-created accounts, and saved results."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import server

RECIPE = {"title": "Pancakes", "servings": "4", "total_time": None,
          "ingredients": [{"name": "flour", "quantity": "2", "unit": "cup"}],
          "steps": [{"instruction": "Mix.", "time": None}]}
TRANSCRIPT = "today we are making pancakes " * 10
ADMIN = {"username": "boss", "password": "adminpass1"}
USER = {"username": "maria", "password": "password123"}


@pytest.fixture(autouse=True)
def fresh_database(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "test.db"))
    server.init_db()
    server.failures.clear()
    monkeypatch.setattr(server, "_generate", lambda system, user: json.dumps(RECIPE))


def sign_in(credentials):
    client = TestClient(server.app)  # every client is its own browser session
    assert client.post("/api/login", json=credentials).status_code == 200
    return client


@pytest.fixture
def admin():
    server.create_user(**{"username": ADMIN["username"], "password": ADMIN["password"], "is_admin": True})
    return sign_in(ADMIN)


@pytest.fixture
def user(admin):
    assert admin.post("/api/admin/users", json=USER).status_code == 200
    return sign_in(USER)


def saved_body(text="Pancakes\nServings: 4"):
    return {"source": "https://youtu.be/dQw4w9WgXcQ", "text": text, "data": RECIPE}


# ---------- sign-up is closed by default ----------

def test_public_signup_is_closed_by_default():
    client = TestClient(server.app)
    assert client.get("/api/config").json() == {"signup": False}
    assert client.post("/api/signup", json=USER).status_code == 403
    assert client.get("/api/me").status_code == 401


def test_public_signup_can_be_switched_on(monkeypatch):
    monkeypatch.setattr(server, "ALLOW_SIGNUP", True)
    client = TestClient(server.app)
    assert client.get("/api/config").json() == {"signup": True}
    assert client.post("/api/signup", json=USER).json()["is_admin"] is False


# ---------- admin creates regular accounts ----------

def test_admin_is_marked_as_admin(admin):
    assert admin.get("/api/me").json() == {"username": "boss", "is_admin": True}


def test_admin_creates_a_regular_account_that_can_sign_in(admin):
    response = admin.post("/api/admin/users", json=USER)
    assert response.status_code == 200 and response.json()["is_admin"] is False
    regular = sign_in(USER)
    assert regular.get("/api/me").json() == {"username": "maria", "is_admin": False}
    # the admin is still signed in as themselves
    assert admin.get("/api/me").json()["username"] == "boss"


def test_admin_cannot_create_duplicates_or_weak_accounts(admin):
    assert admin.post("/api/admin/users", json=USER).status_code == 200
    assert admin.post("/api/admin/users", json={**USER, "username": "MARIA"}).status_code == 409
    assert admin.post("/api/admin/users", json={"username": "bobby", "password": "short"}).status_code == 400
    assert admin.post("/api/admin/users", json={"username": "bad name", "password": "password123"}).status_code == 400


def test_regular_user_cannot_use_admin_routes(user):
    assert user.post("/api/admin/users", json={"username": "sneaky", "password": "password123"}).status_code == 403
    assert user.get("/api/admin/users").status_code == 403
    assert TestClient(server.app).post("/api/login", json={"username": "sneaky", "password": "password123"}).status_code == 401


def test_anonymous_visitor_cannot_use_admin_routes():
    anonymous = TestClient(server.app)
    assert anonymous.post("/api/admin/users", json=USER).status_code == 401
    assert anonymous.get("/api/admin/users").status_code == 401


def test_user_list_shows_roles_and_counts_but_no_secrets(admin, user):
    user.post("/api/results", json=saved_body())
    users = admin.get("/api/admin/users").json()
    assert users == [{"username": "boss", "is_admin": True, "saved": 0},
                     {"username": "maria", "is_admin": False, "saved": 1}]
    assert "hash" not in json.dumps(users) and "password" not in json.dumps(users)


# ---------- generate, save, sign out ----------

def test_regular_user_can_generate_save_and_log_out(user):
    generated = user.post("/api/extract", json={"text": TRANSCRIPT}).json()
    saved = user.post("/api/results", json={"source": TRANSCRIPT, "text": generated["text"],
                                            "data": generated["json"]})
    assert saved.status_code == 200 and saved.json()["title"] == "Pancakes"
    listing = user.get("/api/results").json()
    assert [r["title"] for r in listing] == ["Pancakes"]
    assert user.get(f"/api/results/{listing[0]['id']}").json()["json"] == RECIPE
    assert user.post("/api/logout").status_code == 200
    assert user.get("/api/results").status_code == 401


def test_saved_recipes_survive_signing_out_and_back_in(user):
    user.post("/api/results", json=saved_body())
    user.post("/api/logout")
    again = sign_in(USER)
    assert len(again.get("/api/results").json()) == 1


def test_newest_saved_recipe_comes_first(user):
    for title in ("First", "Second"):
        user.post("/api/results", json=saved_body(title))
    assert [r["title"] for r in user.get("/api/results").json()] == ["Second", "First"]


def test_saving_requires_sign_in():
    assert TestClient(server.app).post("/api/results", json=saved_body()).status_code == 401
    assert TestClient(server.app).get("/api/results").status_code == 401


@pytest.mark.parametrize("body", [{"source": "x", "text": "", "data": {}},
                                  {"source": "x", "text": "ok", "data": "not an object"},
                                  {"source": "x", "text": "ok"}])
def test_saving_rejects_malformed_requests(user, body):
    assert user.post("/api/results", json=body).status_code == 422


def test_saving_is_capped_per_user(user, monkeypatch):
    monkeypatch.setattr(server, "MAX_SAVED_PER_USER", 2)
    assert user.post("/api/results", json=saved_body("a")).status_code == 200
    assert user.post("/api/results", json=saved_body("b")).status_code == 200
    assert user.post("/api/results", json=saved_body("c")).status_code == 400


def test_delete_own_saved_recipe(user):
    rid = user.post("/api/results", json=saved_body()).json()["id"]
    assert user.delete(f"/api/results/{rid}").status_code == 200
    assert user.get("/api/results").json() == []
    assert user.delete(f"/api/results/{rid}").status_code == 404


# ---------- privacy between accounts ----------

def test_users_cannot_see_or_delete_each_others_recipes(admin, user):
    rid = user.post("/api/results", json=saved_body()).json()["id"]
    admin.post("/api/admin/users", json={"username": "bobby", "password": "password123"})
    other = sign_in({"username": "bobby", "password": "password123"})
    assert other.get("/api/results").json() == []
    assert other.get(f"/api/results/{rid}").status_code == 404
    assert other.delete(f"/api/results/{rid}").status_code == 404
    assert len(user.get("/api/results").json()) == 1  # still there


def test_even_the_admin_cannot_read_a_users_recipes(admin, user):
    rid = user.post("/api/results", json=saved_body()).json()["id"]
    assert admin.get("/api/results").json() == []
    assert admin.get(f"/api/results/{rid}").status_code == 404


# ---------- two separate sessions at once ----------

def test_two_browser_sessions_stay_independent(admin, user):
    assert admin.get("/api/me").json()["username"] == "boss"
    assert user.get("/api/me").json()["username"] == "maria"
    user.post("/api/logout")
    assert user.get("/api/me").status_code == 401
    assert admin.get("/api/me").status_code == 200  # the admin session is unaffected


# ---------- command line and old databases ----------

def test_create_admin_command(monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "adminpass1")
    assert server.cli(["server.py", "create-admin", "root"]) == 0
    assert sign_in({"username": "root", "password": "adminpass1"}).get("/api/me").json()["is_admin"] is True
    assert server.cli(["server.py", "create-admin", "root"]) == 1  # already exists


def test_create_admin_command_rejects_weak_password(monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "short")
    assert server.cli(["server.py", "create-admin", "root"]) == 1


def test_cli_prints_usage_for_unknown_commands():
    assert server.cli(["server.py"]) == 2


def test_database_from_the_earlier_version_is_upgraded(tmp_path, monkeypatch):
    old = tmp_path / "old.db"
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE NOT NULL, "
                     "salt BLOB NOT NULL, password_hash BLOB NOT NULL)")
        salt = b"s" * 16
        conn.execute("INSERT INTO users (username, salt, password_hash) VALUES (?, ?, ?)",
                     ("veteran", salt, server.hash_password("password123", salt)))
    conn.close()
    monkeypatch.setattr(server, "DB_PATH", str(old))
    server.init_db()
    client = sign_in({"username": "veteran", "password": "password123"})
    assert client.get("/api/me").json() == {"username": "veteran", "is_admin": False}
