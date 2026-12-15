"""Recipe extractor website: user accounts, an administrator, and saved recipes.

Start the site:
    uv run uvicorn server:app          and open http://127.0.0.1:8000

On the very first start it creates an administrator account named "admin" with a
random password and prints it in this terminal ONCE. Two ways to sign in:
  * Admin sign in tab: the administrator, who can create regular accounts.
  * Sign in / Create account tabs: regular users, who can make their own account,
    then extract and save recipes.

Command line (run these from this folder):
    uv run python server.py create-admin NAME      add another administrator
    uv run python server.py reset-password NAME    set a new password for any account

Files: server.py (this file), recipe_extractor.py, and a static/ folder
(index.html, style.css, app.js) that you can edit freely.

Optional environment variables:
  MODEL_NAME       default Qwen/Qwen2.5-7B-Instruct (try Qwen/Qwen2.5-1.5B-Instruct without a GPU)
  LORA_DIR         fine-tuned adapter folder, used if it exists (default qwen-recipe-lora)
  DB_PATH          database file (default users.db)
  ALLOW_SIGNUP=0   stop people creating their own accounts (default: allowed)
  COOKIE_SECURE=1  set this when the site is served over HTTPS
  ADMIN_USERNAME   name for the automatic first administrator (default admin)
  ADMIN_PASSWORD   password for the automatic first administrator, and for the command
                   line tools, instead of a random or typed one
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
from contextlib import asynccontextmanager, closing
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
DB_PATH = os.environ.get("DB_PATH", "users.db")
ALLOW_SIGNUP = os.environ.get("ALLOW_SIGNUP", "1") != "0"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
SESSION_SECONDS = 7 * 24 * 3600
MAX_SAVED_PER_USER = 200
USERNAME = re.compile(r"^[A-Za-z0-9_]{3,30}$")
YOUTUBE_ID = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/)|youtu\.be/)([\w-]{11})")

@asynccontextmanager
async def lifespan(app):
    ensure_admin()  # runs when the server starts, not when the module is imported
    yield


app = FastAPI(lifespan=lifespan)


# ---------- Database and passwords ----------

def db():
    return closing(sqlite3.connect(DB_PATH))


def init_db():
    with db() as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE NOT NULL,
            salt BLOB NOT NULL, password_hash BLOB NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0)""")
        # Databases made by the earlier version have no is_admin column.
        if "is_admin" not in [row[1] for row in conn.execute("PRAGMA table_info(users)")]:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL,
            title TEXT NOT NULL, source TEXT NOT NULL, text TEXT NOT NULL, data TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS results_by_user ON results (user_id)")


init_db()


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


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


# ---------- Account routes ----------

class Credentials(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)


class LoginRequest(Credentials):
    # The web page always says which sign-in tab was used; API clients may leave it out.
    role: Literal["user", "admin"] | None = None


@app.get("/api/config")
def config():
    return {"signup": ALLOW_SIGNUP}


@app.post("/api/signup")
def signup(body: Credentials, response: Response):
    if not ALLOW_SIGNUP:
        raise HTTPException(403, "Sign-up is closed. Ask an administrator for an account.")
    user_id = create_user(body.username, body.password)
    start_session(response, user_id)
    return {"username": body.username, "is_admin": False}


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


# ---------- Administrator routes ----------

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
model_lock = threading.Lock()  # one extraction at a time; the model runs on one GPU


def get_generate():
    global _generate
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


# ---------- First-run administrator and command line tools ----------

def ensure_admin():
    """If there is no administrator yet, create one and print its password once."""
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE is_admin = 1").fetchone():
            return
    username = os.environ.get("ADMIN_USERNAME", "admin")
    chosen = os.environ.get("ADMIN_PASSWORD")
    password = chosen or secrets.token_urlsafe(9)
    try:
        create_user(username, password, is_admin=True)
    except HTTPException as error:
        print(f"\nNo administrator exists, and one could not be created: {error.detail}\n"
              f"Make one with: uv run python server.py create-admin SOMENAME\n")
        return
    shown = "(the ADMIN_PASSWORD you set)" if chosen else password
    print("\n" + "=" * 60 +
          f"\n  First start: administrator account created\n"
          f"    username: {username}\n    password: {shown}\n"
          f"  Use the 'Admin sign in' tab. This password is shown only once.\n"
          f"  Lost it? uv run python server.py reset-password {username}\n" + "=" * 60 + "\n")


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


def ask_password():
    import getpass
    password = os.environ.get("ADMIN_PASSWORD")
    if password:
        return password
    password = getpass.getpass("Password (8+ characters): ")
    if getpass.getpass("Repeat password: ") != password:
        print("The passwords don't match.")
        return None
    return password


def cli(argv):
    if len(argv) != 3 or argv[1] not in ("create-admin", "reset-password"):
        print("Usage: python server.py create-admin NAME | reset-password NAME")
        return 2
    command, username = argv[1], argv[2]
    password = ask_password()
    if password is None:
        return 1
    try:
        if command == "create-admin":
            create_user(username, password, is_admin=True)
            print(f"Administrator '{username}' created. Sign in with the Admin sign in tab.")
        else:
            set_password(username, password)
            print(f"Password changed for '{username}'. They have been signed out everywhere.")
    except HTTPException as error:
        print(error.detail)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv))
