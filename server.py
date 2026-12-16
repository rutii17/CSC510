"""Recipe extractor website: administrator + regular users, password sign-in, saved recipes.

ONE-TIME SETUP (run once, from a shell on the machine or container that hosts the app):
    uv run python server.py setup
It prompts for the administrator's username and password and stores the account,
with the admin role and a hashed password, in the database. If an administrator
already exists it says so and exits without changing anything.

START THE SITE:
    uv run uvicorn server:app          then open http://127.0.0.1:8000

HOW ACCOUNTS WORK
  * There is no self-registration and no email. Only the administrator can create
    or delete regular accounts (in the Accounts panel after signing in on the
    "Admin sign in" tab). Regular users sign in on the "Sign in" tab.
  * The server checks the admin role on every account-management request.

LOST THE ADMIN PASSWORD (or any user's):
    uv run python server.py reset-password USERNAME

Files: server.py (this file), recipe_extractor.py, and a static/ folder
(index.html, style.css, app.js) that you can edit freely.

Optional environment variables:
  MODEL_NAME       default Qwen/Qwen2.5-7B-Instruct (try Qwen/Qwen2.5-1.5B-Instruct without a GPU)
  VLLM_URL         vLLM server, e.g. http://10.0.0.12:8000/v1. When set, no model is loaded
                   here; MODEL_NAME must match the name vLLM serves
  VLLM_API_KEY     the key vLLM was started with
  MAX_TOKENS       longest reply to ask vLLM for (default 2048)
  LORA_DIR         fine-tuned adapter folder, used if it exists (default qwen-recipe-lora)
  DB_PATH          database file (default users.db)
  COOKIE_SECURE=1  set this when the site is served over HTTPS
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from recipe_extractor import extract

BASE = Path(__file__).parent
MODEL_NAME = os.environ.get("MODEL_NAME", "Qwen/Qwen2.5-7B-Instruct")
LORA_DIR = os.environ.get("LORA_DIR", "qwen-recipe-lora")
VLLM_URL = os.environ.get("VLLM_URL", "").rstrip("/")
VLLM_API_KEY = os.environ.get("VLLM_API_KEY", "")
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "2048"))
VLLM_TIMEOUT = 900  # seconds; CPU inference is slow
DB_PATH = os.environ.get("DB_PATH", "users.db")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
SESSION_SECONDS = 7 * 24 * 3600
MAX_SAVED_PER_USER = 200
USERNAME = re.compile(r"^[A-Za-z0-9_]{3,30}$")
YOUTUBE_ID = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/)|youtu\.be/)([\w-]{11})")

app = FastAPI()


# ---------- Database and passwords ----------

def db():
    return closing(sqlite3.connect(DB_PATH))


def init_db():
    with db() as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE NOT NULL,
            salt BLOB NOT NULL, password_hash BLOB NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0)""")
        # Databases made by earlier versions have no is_admin column.
        if "is_admin" not in [row[1] for row in conn.execute("PRAGMA table_info(users)")]:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL,
            title TEXT NOT NULL, source TEXT NOT NULL, text TEXT NOT NULL, data TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS results_by_user ON results (user_id)")
        try:  # the database itself refuses a second administrator
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_admin ON users (is_admin) WHERE is_admin = 1")
        except sqlite3.IntegrityError:
            pass  # an older database already holds several admins; leave it alone


init_db()


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def admin_username():
    """The administrator's username, or None if setup has not been run."""
    with db() as conn:
        row = conn.execute("SELECT username FROM users WHERE is_admin = 1 LIMIT 1").fetchone()
    return row[0] if row else None


def create_user(username, password, is_admin=False):
    """Add an account and return its id. Raises HTTPException if it can't be made."""
    if not USERNAME.match(username):
        raise HTTPException(400, "Username must be 3-30 letters, numbers or underscores.")
    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    salt = secrets.token_bytes(16)
    try:
        with db() as conn, conn:
            cursor = conn.execute(
                "INSERT INTO users (username, salt, password_hash, is_admin) VALUES (?, ?, ?, ?)",
                (username, salt, hash_password(password, salt), int(is_admin)))
            return cursor.lastrowid
    except sqlite3.IntegrityError:
        if is_admin and admin_username():
            raise HTTPException(409, "An administrator already exists.")
        raise HTTPException(409, "That username is already taken.")


def start_session(response, user_id):
    token = secrets.token_urlsafe(32)
    with db() as conn, conn:
        conn.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                     (digest(token), user_id, time.time() + SESSION_SECONDS))
    response.set_cookie("session", token, max_age=SESSION_SECONDS, httponly=True,
                        samesite="lax", secure=COOKIE_SECURE)


def current_user(request: Request):
    token = request.cookies.get("session")
    if not token:
        raise HTTPException(401, "Please sign in.")
    with db() as conn:
        row = conn.execute(
            "SELECT users.id, users.username, users.is_admin FROM sessions "
            "JOIN users ON users.id = sessions.user_id "
            "WHERE token_hash = ? AND expires > ?", (digest(token), time.time())).fetchone()
    if not row:
        raise HTTPException(401, "Please sign in.")
    return {"id": row[0], "username": row[1], "is_admin": bool(row[2])}


def require_admin(user=Depends(current_user)):
    """Server-side role check used by every account-management route."""
    if not user["is_admin"]:
        raise HTTPException(403, "Administrators only.")
    return user


# Slow down password guessing: 10 failed sign-ins per address per 15 minutes.
failures = {}


def check_rate_limit(request):
    ip = request.client.host if request.client else "unknown"
    recent = [t for t in failures.get(ip, []) if t > time.time() - 900]
    failures[ip] = recent
    if len(recent) >= 10:
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    return ip


# ---------- Sign in and out ----------

class Credentials(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)


class LoginRequest(Credentials):
    # The web page says which sign-in tab was used; API clients may leave it out.
    role: Literal["user", "admin"] | None = None


@app.post("/api/login")
def login(body: LoginRequest, request: Request, response: Response):
    ip = check_rate_limit(request)
    with db() as conn:
        row = conn.execute(
            "SELECT id, username, salt, password_hash, is_admin FROM users WHERE username = ?",
            (body.username,)).fetchone()
    salt = row[2] if row else b"\0" * 16  # same work whether or not the user exists
    candidate = hash_password(body.password, salt)
    if not row or not hmac.compare_digest(candidate, row[3]):
        failures[ip].append(time.time())
        raise HTTPException(401, "Wrong username or password.")
    # Only reached with the right password, so these messages leak nothing to guessers.
    if body.role == "admin" and not row[4]:
        raise HTTPException(403, "This account is not an administrator. Use the Sign in tab.")
    if body.role == "user" and row[4]:
        raise HTTPException(403, "This is an administrator account. Use the Admin sign in tab.")
    start_session(response, row[0])
    return {"username": row[1], "is_admin": bool(row[4])}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get("session")
    if token:
        with db() as conn, conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest(token),))
    response.delete_cookie("session")
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"username": user["username"], "is_admin": user["is_admin"]}


# ---------- Administrator routes: create and delete regular accounts ----------

@app.post("/api/admin/users")
def admin_create_user(body: Credentials, admin=Depends(require_admin)):
    """Create a regular (non-admin) account. The admin stays signed in as themselves."""
    create_user(body.username, body.password)
    return {"username": body.username, "is_admin": False}


@app.get("/api/admin/users")
def admin_list_users(admin=Depends(require_admin)):
    with db() as conn:
        rows = conn.execute(
            "SELECT users.username, users.is_admin, COUNT(results.id) FROM users "
            "LEFT JOIN results ON results.user_id = users.id "
            "GROUP BY users.id ORDER BY users.id").fetchall()
    return [{"username": u, "is_admin": bool(a), "saved": n} for u, a, n in rows]


@app.delete("/api/admin/users/{username}")
def admin_delete_user(username: str, admin=Depends(require_admin)):
    """Delete a regular account together with its sessions and saved recipes."""
    with db() as conn, conn:
        row = conn.execute("SELECT id, is_admin FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise HTTPException(404, "No such account.")
        if row[1]:
            raise HTTPException(400, "The administrator account can't be deleted.")
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row[0],))
        conn.execute("DELETE FROM results WHERE user_id = ?", (row[0],))
        conn.execute("DELETE FROM users WHERE id = ?", (row[0],))
    return {"ok": True}


# ---------- Recipe extraction ----------

def get_transcript(text):
    """Fetch captions if `text` is a YouTube link; otherwise return the text itself."""
    text = text.strip()
    match = YOUTUBE_ID.search(text) if len(text) < 300 else None
    if not match:
        return text
    from youtube_transcript_api import YouTubeTranscriptApi
    try:
        fetched = YouTubeTranscriptApi().fetch(match.group(1), languages=["en"])
    except Exception:
        raise HTTPException(
            400, "Could not get captions for this video. It may have none. "
                 "Paste the transcript into the box instead.")
    return " ".join(snippet.text for snippet in fetched)


def format_recipe(recipe):
    lines = [recipe.get("title") or "Recipe"]
    if recipe.get("servings"):
        lines.append(f"Servings: {recipe['servings']}")
    if recipe.get("total_time"):
        lines.append(f"Total time: {recipe['total_time']}")
    lines += ["", "Ingredients"]
    for item in recipe["ingredients"]:
        amount = " ".join(str(p) for p in (item.get("quantity"), item.get("unit")) if p)
        lines.append(f"- {amount + ' ' if amount else ''}{item.get('name', '')}")
    lines += ["", "Instructions"]
    for number, step in enumerate(recipe["steps"], 1):
        time_note = f" ({step['time']})" if step.get("time") else ""
        lines.append(f"{number}. {step.get('instruction', '')}{time_note}")
    return "\n".join(lines)


_generate = None
model_lock = threading.Lock()  # one extraction at a time; there is one model

TEXT_OR_NULL = {"type": ["string", "null"]}


def _object(**properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


# Same shape as SCHEMA in recipe_extractor.py. vLLM only lets the model write JSON that fits it.
RECIPE_SCHEMA = _object(
    title=TEXT_OR_NULL, servings=TEXT_OR_NULL, total_time=TEXT_OR_NULL,
    ingredients={"type": "array", "items": _object(
        name={"type": "string"}, quantity=TEXT_OR_NULL, unit=TEXT_OR_NULL)},
    steps={"type": "array", "items": _object(
        instruction={"type": "string"}, time=TEXT_OR_NULL)})


def vllm_generate(system, user):
    """Ask the vLLM server (OpenAI-compatible API) for a reply."""
    body = {
        "model": MODEL_NAME, "temperature": 0, "max_tokens": MAX_TOKENS,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "recipe", "schema": RECIPE_SCHEMA}},
    }
    request = urllib.request.Request(
        f"{VLLM_URL}/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {VLLM_API_KEY}"})
    try:
        with urllib.request.urlopen(request, timeout=VLLM_TIMEOUT) as response:
            choice = json.load(response)["choices"][0]
    except urllib.error.HTTPError as error:
        print(f"vLLM returned {error.code}: {error.read().decode(errors='replace')[:500]}", file=sys.stderr)
        raise HTTPException(502, f"The model server rejected the request (HTTP {error.code}).")
    except OSError as error:  # refused, unreachable or timed out
        print(f"vLLM unreachable at {VLLM_URL}: {error}", file=sys.stderr)
        raise HTTPException(503, "The model server is not reachable. Try again in a few minutes.")
    if choice["finish_reason"] == "length":  # cut off; asking again would be cut off too
        raise HTTPException(502, "The recipe was too long for the model. Try a shorter transcript.")
    return choice["message"]["content"]


def get_generate():
    global _generate
    if _generate is None and VLLM_URL:
        _generate = vllm_generate
    if _generate is None:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
        model = AutoModelForCausalLM.from_pretrained(MODEL_NAME, torch_dtype="auto", device_map="auto")
        if Path(LORA_DIR).is_dir():
            from peft import PeftModel
            model = PeftModel.from_pretrained(model, LORA_DIR)
        model.eval()

        def generate(system, user):
            messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
            inputs = tokenizer.apply_chat_template(
                messages, add_generation_prompt=True, return_dict=True,
                return_tensors="pt").to(model.device)
            with torch.no_grad():
                output = model.generate(**inputs, max_new_tokens=4096, do_sample=False)
            return tokenizer.decode(output[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)

        _generate = generate
    return _generate


class ExtractRequest(BaseModel):
    text: str = Field(max_length=300000)


@app.post("/api/extract")
def extract_recipe(body: ExtractRequest, user=Depends(current_user)):
    if not body.text.strip():
        raise HTTPException(400, "Paste a YouTube link or a transcript first.")
    transcript = get_transcript(body.text)
    if len(transcript.split()) < 20:
        raise HTTPException(400, "That transcript is too short to contain a recipe.")
    try:
        with model_lock:
            recipe = extract(transcript, get_generate())
    except ValueError as error:
        raise HTTPException(502, f"The model did not return a usable recipe ({error}). Try again.")
    return {"text": format_recipe(recipe), "json": recipe}


# ---------- Saved results (each user sees only their own) ----------

class SaveRequest(BaseModel):
    source: str = Field(max_length=300000)
    text: str = Field(min_length=1, max_length=100000)
    data: dict


@app.post("/api/results")
def save_result(body: SaveRequest, user=Depends(current_user)):
    with db() as conn, conn:
        saved = conn.execute("SELECT COUNT(*) FROM results WHERE user_id = ?", (user["id"],)).fetchone()[0]
        if saved >= MAX_SAVED_PER_USER:
            raise HTTPException(400, f"You can save up to {MAX_SAVED_PER_USER} recipes. Delete some first.")
        title = body.text.splitlines()[0].strip()[:200] or "Recipe"
        cursor = conn.execute(
            "INSERT INTO results (user_id, created, title, source, text, data) VALUES (?, ?, ?, ?, ?, ?)",
            (user["id"], time.time(), title, body.source, body.text, json.dumps(body.data)))
    return {"id": cursor.lastrowid, "title": title}


@app.get("/api/results")
def list_results(user=Depends(current_user)):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, title, created FROM results WHERE user_id = ? ORDER BY id DESC",
            (user["id"],)).fetchall()
    return [{"id": i, "title": t, "created": c} for i, t, c in rows]


@app.get("/api/results/{result_id}")
def get_result(result_id: int, user=Depends(current_user)):
    with db() as conn:
        row = conn.execute(
            "SELECT id, title, created, source, text, data FROM results WHERE id = ? AND user_id = ?",
            (result_id, user["id"])).fetchone()
    if not row:  # 404 (not 403) so nobody can probe which ids belong to others
        raise HTTPException(404, "Recipe not found.")
    return {"id": row[0], "title": row[1], "created": row[2], "source": row[3],
            "text": row[4], "json": json.loads(row[5])}


@app.delete("/api/results/{result_id}")
def delete_result(result_id: int, user=Depends(current_user)):
    with db() as conn, conn:
        deleted = conn.execute("DELETE FROM results WHERE id = ? AND user_id = ?",
                               (result_id, user["id"])).rowcount
    if not deleted:
        raise HTTPException(404, "Recipe not found.")
    return {"ok": True}


# ---------- Pages ----------

@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


# ---------- Command line: one-time setup, and password reset ----------

def set_password(username, password):
    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    salt = secrets.token_bytes(16)
    with db() as conn, conn:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise HTTPException(404, f"No account named '{username}'.")
        conn.execute("UPDATE users SET salt = ?, password_hash = ? WHERE id = ?",
                     (salt, hash_password(password, salt), row[0]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row[0],))  # sign out everywhere


def prompt_new_password(label):
    import getpass
    password = getpass.getpass(f"{label} password (8+ characters): ")
    if getpass.getpass("Repeat password: ") != password:
        print("The passwords don't match. Nothing was saved.")
        return None
    return password


def setup():
    """One-time setup: create the administrator. Does nothing if one already exists."""
    init_db()
    existing = admin_username()
    if existing:
        print(f"An administrator already exists ('{existing}'). Setup is a one-time step, "
              "so nothing was changed.\nForgot the password? Run: python server.py reset-password "
              f"{existing}")
        return 0
    username = input("Admin username: ").strip()
    password = prompt_new_password("Admin")
    if password is None:
        return 1
    try:
        create_user(username, password, is_admin=True)
    except HTTPException as error:
        print(error.detail)
        return 1
    print(f"Administrator '{username}' created. Start the site with: uv run uvicorn server:app")
    return 0


def cli(argv):
    if len(argv) == 2 and argv[1] == "setup":
        return setup()
    if len(argv) == 3 and argv[1] == "reset-password":
        password = prompt_new_password("New")
        if password is None:
            return 1
        try:
            set_password(argv[2], password)
        except HTTPException as error:
            print(error.detail)
            return 1
        print(f"Password changed for '{argv[2]}'. They have been signed out everywhere.")
        return 0
    print("Usage:\n  python server.py setup                    (one time: create the administrator)\n"
          "  python server.py reset-password USERNAME")
    return 2


if __name__ == "__main__":
    sys.exit(cli(sys.argv))
