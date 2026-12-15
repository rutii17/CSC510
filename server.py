"""Recipe extractor website with accounts: sign up, sign in, sign out.

Run:  uv run uvicorn server:app      then open http://127.0.0.1:8000

Files: server.py (this file), recipe_extractor.py, and a static/ folder
(index.html, style.css, app.js) that you can edit freely.

Optional environment variables:
  MODEL_NAME       default Qwen/Qwen2.5-7B-Instruct (try Qwen/Qwen2.5-1.5B-Instruct without a GPU)
  LORA_DIR         fine-tuned adapter folder, used if it exists (default qwen-recipe-lora)
  DB_PATH          account database file (default users.db)
  COOKIE_SECURE=1  set this when the site is served over HTTPS
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from recipe_extractor import extract

BASE = Path(__file__).parent
MODEL_NAME = os.environ.get("MODEL_NAME", "Qwen/Qwen2.5-7B-Instruct")
LORA_DIR = os.environ.get("LORA_DIR", "qwen-recipe-lora")
DB_PATH = os.environ.get("DB_PATH", "users.db")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
SESSION_SECONDS = 7 * 24 * 3600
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
            salt BLOB NOT NULL, password_hash BLOB NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL)""")


init_db()


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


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
            "SELECT users.id, users.username FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE token_hash = ? AND expires > ?", (digest(token), time.time())).fetchone()
    if not row:
        raise HTTPException(401, "Please sign in.")
    return {"id": row[0], "username": row[1]}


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


@app.post("/api/signup")
def signup(body: Credentials, response: Response):
    if not USERNAME.match(body.username):
        raise HTTPException(400, "Username must be 3-30 letters, numbers or underscores.")
    if len(body.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    salt = secrets.token_bytes(16)
    try:
        with db() as conn, conn:
            cursor = conn.execute(
                "INSERT INTO users (username, salt, password_hash) VALUES (?, ?, ?)",
                (body.username, salt, hash_password(body.password, salt)))
            user_id = cursor.lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, "That username is already taken.")
    start_session(response, user_id)
    return {"username": body.username}


@app.post("/api/login")
def login(body: Credentials, request: Request, response: Response):
    ip = check_rate_limit(request)
    with db() as conn:
        row = conn.execute("SELECT id, username, salt, password_hash FROM users WHERE username = ?",
                           (body.username,)).fetchone()
    salt = row[2] if row else b"\0" * 16  # same work whether or not the user exists
    candidate = hash_password(body.password, salt)
    if not row or not hmac.compare_digest(candidate, row[3]):
        failures[ip].append(time.time())
        raise HTTPException(401, "Wrong username or password.")
    start_session(response, row[0])
    return {"username": row[1]}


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
    return {"username": user["username"]}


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


# ---------- Pages ----------

@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
