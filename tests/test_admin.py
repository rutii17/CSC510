"""One-time setup, the administrator role, creating and deleting users, and saved recipes."""
import builtins
import getpass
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


def sign_in(credentials, role=None):
    client = TestClient(server.app)  # every client is its own browser session
    body = {**credentials, **({"role": role} if role else {})}
    assert client.post("/api/login", json=body).status_code == 200
    return client


@pytest.fixture
def admin():
    server.create_user(ADMIN["username"], ADMIN["password"], is_admin=True)
    return sign_in(ADMIN, "admin")


@pytest.fixture
def user(admin):
    assert admin.post("/api/admin/users", json=USER).status_code == 200
    return sign_in(USER, "user")


def saved_body(text="Pancakes\nServings: 4"):
    return {"source": "https://youtu.be/dQw4w9WgXcQ", "text": text, "data": RECIPE}


def answer_prompts(monkeypatch, username=None, passwords=()):
    """Stand in for the person typing at the terminal."""
    asked = []
    monkeypatch.setattr(builtins, "input", lambda prompt="": asked.append(prompt) or username)
    queue = iter(passwords)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": asked.append(prompt) or next(queue))
    return asked


# ---------- the one-time setup command ----------

def test_setup_prompts_for_username_and_password_and_creates_the_admin(monkeypatch, capsys):
    asked = answer_prompts(monkeypatch, "boss", ["adminpass1", "adminpass1"])
    assert server.cli(["server.py", "setup"]) == 0
    assert any("username" in p.lower() for p in asked) and sum("assword" in p for p in asked) == 2
    assert "created" in capsys.readouterr().out
    with sqlite3.connect(server.DB_PATH) as conn:
        username, is_admin, stored = conn.execute("SELECT username, is_admin, password_hash FROM users").fetchone()
    assert (username, is_admin) == ("boss", 1)
    assert b"adminpass1" not in stored                       # saved hashed, not as typed
    assert sign_in(ADMIN, "admin").get("/api/me").json() == {"username": "boss", "is_admin": True}


def test_setup_reports_and_exits_when_an_admin_already_exists(monkeypatch, capsys):
    server.create_user("first", "adminpass1", is_admin=True)
    asked = answer_prompts(monkeypatch, "second", ["adminpass2", "adminpass2"])
    assert server.cli(["server.py", "setup"]) == 0
    assert "already exists" in capsys.readouterr().out
    assert asked == []                                        # it never even asked
    with sqlite3.connect(server.DB_PATH) as conn:
        assert conn.execute("SELECT username FROM users WHERE is_admin = 1").fetchall() == [("first",)]


def test_setup_creates_nothing_when_the_passwords_do_not_match(monkeypatch, capsys):
    answer_prompts(monkeypatch, "boss", ["adminpass1", "different-pass"])
    assert server.cli(["server.py", "setup"]) == 1
    assert server.admin_username() is None and "don't match" in capsys.readouterr().out


@pytest.mark.parametrize("name,password", [("ab", "adminpass1"), ("has space", "adminpass1"), ("boss", "short")])
def test_setup_rejects_bad_usernames_and_weak_passwords(monkeypatch, name, password):
    answer_prompts(monkeypatch, name, [password, password])
    assert server.cli(["server.py", "setup"]) == 1
    assert server.admin_username() is None


def test_setup_works_on_a_fresh_database_file(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "brand-new.db"))   # does not exist yet
    answer_prompts(monkeypatch, "boss", ["adminpass1", "adminpass1"])
    assert server.cli(["server.py", "setup"]) == 0


def test_the_database_itself_refuses_a_second_administrator():
    server.create_user("first", "adminpass1", is_admin=True)
    with pytest.raises(server.HTTPException) as error:
        server.create_user("second", "adminpass2", is_admin=True)
    assert error.value.status_code == 409 and "already exists" in error.value.detail


def test_starting_the_server_does_not_create_an_admin(capsys):
    with TestClient(server.app):
        pass
    assert server.admin_username() is None and capsys.readouterr().out == ""


def test_cli_prints_usage_for_unknown_commands(capsys):
    assert server.cli(["server.py"]) == 2
    assert server.cli(["server.py", "create-admin", "x"]) == 2


# ---------- the admin creates regular accounts ----------

def test_admin_is_marked_as_admin(admin):
    assert admin.get("/api/me").json() == {"username": "boss", "is_admin": True}


def test_admin_creates_a_regular_account_that_can_sign_in(admin):
    response = admin.post("/api/admin/users", json=USER)
    assert response.status_code == 200 and response.json()["is_admin"] is False
    assert sign_in(USER).get("/api/me").json() == {"username": "maria", "is_admin": False}
    assert admin.get("/api/me").json()["username"] == "boss"          # admin still signed in


def test_admin_created_account_is_always_regular(admin):
    admin.post("/api/admin/users", json={**USER, "is_admin": True})   # extra field must be ignored
    assert sign_in(USER).get("/api/me").json()["is_admin"] is False


def test_admin_cannot_create_duplicates_or_weak_accounts(admin):
    assert admin.post("/api/admin/users", json=USER).status_code == 200
    assert admin.post("/api/admin/users", json={**USER, "username": "MARIA"}).status_code == 409
    assert admin.post("/api/admin/users", json={"username": "bobby", "password": "short"}).status_code == 400
    assert admin.post("/api/admin/users", json={"username": "bad name", "password": "password123"}).status_code == 400


def test_user_list_shows_roles_and_counts_but_no_secrets(admin, user):
    user.post("/api/results", json=saved_body())
    users = admin.get("/api/admin/users").json()
    assert users == [{"username": "boss", "is_admin": True, "saved": 0},
                     {"username": "maria", "is_admin": False, "saved": 1}]
    assert "hash" not in json.dumps(users) and "password" not in json.dumps(users)


# ---------- the admin deletes regular accounts ----------

def test_admin_deletes_a_regular_account_completely(admin, user):
    user.post("/api/results", json=saved_body())
    assert admin.delete("/api/admin/users/maria").status_code == 200
    assert user.get("/api/me").status_code == 401                       # their session is gone
    assert TestClient(server.app).post("/api/login", json=USER).status_code == 401
    with sqlite3.connect(server.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM results").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id NOT IN (SELECT id FROM users)").fetchone()[0] == 0
    assert [u["username"] for u in admin.get("/api/admin/users").json()] == ["boss"]


def test_deleting_one_user_leaves_the_others_alone(admin, user):
    admin.post("/api/admin/users", json={"username": "bobby", "password": "password123"})
    other = sign_in({"username": "bobby", "password": "password123"})
    other.post("/api/results", json=saved_body("Bobby's soup"))
    admin.delete("/api/admin/users/maria")
    assert other.get("/api/me").status_code == 200
    assert [r["title"] for r in other.get("/api/results").json()] == ["Bobby's soup"]


def test_deleted_username_can_be_used_again(admin, user):
    admin.delete("/api/admin/users/maria")
    assert admin.post("/api/admin/users", json=USER).status_code == 200


def test_delete_is_case_insensitive_and_unknown_names_give_404(admin, user):
    assert admin.delete("/api/admin/users/MARIA").status_code == 200
    assert admin.delete("/api/admin/users/maria").status_code == 404
    assert admin.delete("/api/admin/users/ghost").status_code == 404


def test_the_administrator_cannot_be_deleted_not_even_by_themselves(admin):
    response = admin.delete("/api/admin/users/boss")
    assert response.status_code == 400
    assert admin.get("/api/me").status_code == 200


# ---------- regular users have no power over accounts (checked on the server) ----------

def test_regular_user_cannot_create_or_delete_accounts(admin, user):
    assert user.post("/api/admin/users", json={"username": "sneaky", "password": "password123"}).status_code == 403
    assert user.delete("/api/admin/users/boss").status_code == 403
    assert user.delete("/api/admin/users/maria").status_code == 403    # not even their own account
    assert user.get("/api/admin/users").status_code == 403
    assert [u["username"] for u in admin.get("/api/admin/users").json()] == ["boss", "maria"]
    assert TestClient(server.app).post("/api/login", json={"username": "sneaky", "password": "password123"}).status_code == 401


def test_anonymous_visitor_cannot_use_account_routes():
    anonymous = TestClient(server.app)
    assert anonymous.post("/api/admin/users", json=USER).status_code == 401
    assert anonymous.get("/api/admin/users").status_code == 401
    assert anonymous.delete("/api/admin/users/anyone").status_code == 401


def test_a_forged_role_in_the_request_changes_nothing(user):
    forged = TestClient(server.app, cookies=user.cookies, headers={"X-Role": "admin"})
    assert forged.post("/api/admin/users", json={"username": "sneaky", "password": "password123", "role": "admin"}).status_code == 403


def test_role_is_read_from_the_database_not_the_cookie(admin, user):
    token = user.cookies.get("session")
    with sqlite3.connect(server.DB_PATH) as conn:
        assert conn.execute("SELECT is_admin FROM users WHERE username='maria'").fetchone()[0] == 0
    assert TestClient(server.app, cookies={"session": token}).get("/api/admin/users").status_code == 403


# ---------- two sign-in methods: user and administrator ----------

def login(credentials, role):
    return TestClient(server.app).post("/api/login", json={**credentials, "role": role})


def test_each_account_type_signs_in_through_its_own_method(admin, user):
    assert login(ADMIN, "admin").status_code == 200
    assert login(USER, "user").status_code == 200


def test_admin_cannot_use_the_user_sign_in(admin):
    response = login(ADMIN, "user")
    assert response.status_code == 403 and "Admin sign in" in response.json()["detail"]


def test_regular_user_cannot_use_the_admin_sign_in(user):
    response = login(USER, "admin")
    assert response.status_code == 403 and "not an administrator" in response.json()["detail"]


def test_wrong_password_looks_the_same_on_both_methods(admin, user):
    for credentials, role in ((ADMIN, "admin"), (USER, "user"), (USER, "admin")):
        response = login({**credentials, "password": "wrong-pass1"}, role)
        assert response.status_code == 401 and response.json()["detail"] == "Wrong username or password."


def test_role_mismatch_does_not_start_a_session(user):
    client = TestClient(server.app)
    assert client.post("/api/login", json={**USER, "role": "admin"}).status_code == 403
    assert client.get("/api/me").status_code == 401


def test_two_browser_sessions_stay_independent(admin, user):
    user.post("/api/logout")
    assert user.get("/api/me").status_code == 401
    assert admin.get("/api/me").status_code == 200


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
    assert len(sign_in(USER).get("/api/results").json()) == 1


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


def test_users_cannot_see_or_delete_each_others_recipes(admin, user):
    rid = user.post("/api/results", json=saved_body()).json()["id"]
    admin.post("/api/admin/users", json={"username": "bobby", "password": "password123"})
    other = sign_in({"username": "bobby", "password": "password123"})
    assert other.get("/api/results").json() == []
    assert other.get(f"/api/results/{rid}").status_code == 404
    assert other.delete(f"/api/results/{rid}").status_code == 404
    assert len(user.get("/api/results").json()) == 1


def test_even_the_admin_cannot_read_a_users_recipes(admin, user):
    rid = user.post("/api/results", json=saved_body()).json()["id"]
    assert admin.get("/api/results").json() == []
    assert admin.get(f"/api/results/{rid}").status_code == 404


# ---------- password reset and old databases ----------

def test_reset_password_command(user, monkeypatch):
    answer_prompts(monkeypatch, passwords=["brand-new-pass1", "brand-new-pass1"])
    assert server.cli(["server.py", "reset-password", "maria"]) == 0
    assert user.get("/api/me").status_code == 401                          # old session ended
    assert login(USER, "user").status_code == 401                          # old password no longer works
    assert login({**USER, "password": "brand-new-pass1"}, "user").status_code == 200


def test_reset_password_rejects_unknown_users_weak_passwords_and_typos(user, monkeypatch):
    answer_prompts(monkeypatch, passwords=["brand-new-pass1", "brand-new-pass1"])
    assert server.cli(["server.py", "reset-password", "ghost"]) == 1
    answer_prompts(monkeypatch, passwords=["short", "short"])
    assert server.cli(["server.py", "reset-password", "maria"]) == 1
    answer_prompts(monkeypatch, passwords=["brand-new-pass1", "typo-pass-22"])
    assert server.cli(["server.py", "reset-password", "maria"]) == 1
    assert login(USER, "user").status_code == 200                          # unchanged


def test_database_from_an_earlier_version_is_upgraded(tmp_path, monkeypatch):
    old = tmp_path / "old.db"
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE NOT NULL, "
                     "salt BLOB NOT NULL, password_hash BLOB NOT NULL)")
        salt = b"s" * 16
        conn.execute("INSERT INTO users (username, salt, password_hash) VALUES (?, ?, ?)",
                     ("veteran", salt, server.hash_password("password123", salt)))
    monkeypatch.setattr(server, "DB_PATH", str(old))
    server.init_db()
    client = sign_in({"username": "veteran", "password": "password123"})
    assert client.get("/api/me").json() == {"username": "veteran", "is_admin": False}
