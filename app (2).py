"""Telegram music bot as a web service (webhook).

Build command: pip install flask gunicorn requests
Start command: gunicorn app:app
Environment variable: BOT_TOKEN
"""
import hashlib
import os
import re
import threading
from urllib.parse import quote, quote_plus

import requests
from flask import Flask, request

TOKEN = os.environ["BOT_TOKEN"]
API = f"https://api.telegram.org/bot{TOKEN}/"


def tg(method, files=None, **data):
    r = requests.post(API + method, data=None if not files else data,
                      json=data if not files else None, files=files, timeout=70)
    result = r.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description"))
    return result["result"]


AUDIUS = "https://api.audius.co/v1"
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_KEY = os.getenv("OLLAMA_API_KEY")
MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b")
MAX_BYTES = 45 * 1024 * 1024  # Telegram bot upload limit is 50 MB

PROMPT = (
    "You are a friendly helper inside a Telegram music bot. "
    "If the user wants a song or artist (including just a name or title), "
    "reply with exactly: MUSIC: <search words>. "
    "Otherwise answer briefly in the user's language, in plain text, "
    "under 80 words. No headings, no code, no markdown."
)


def audius(path, **params):
    r = requests.get(AUDIUS + path, params={"app_name": "tg_music_bot", **params},
                     timeout=20)
    r.raise_for_status()
    return r.json()["data"]


def say(chat_id, text, **extra):
    tg("sendMessage", chat_id=chat_id, text=text, **extra)


def search(chat_id, query):
    try:
        found = audius("/tracks/search", query=query)
    except Exception as e:
        print("Audius error:", e)
        found = []
    tracks = [t for t in found
              if t.get("is_streamable", True) and not t.get("is_stream_gated")][:8]
    rows = [[{"text": f"{t['user']['name']} - {t['title']}"[:64],
              "callback_data": t["id"]}] for t in tracks]
    q = quote_plus(query)
    rows.append([
        {"text": "YouTube Music", "url": f"https://music.youtube.com/search?q={q}"},
        {"text": "Spotify", "url": f"https://open.spotify.com/search/{quote(query, safe='')}"},
    ])
    text = ("Full songs from Audius (independent uploads). "
            "For the official original, use the buttons below."
            if tracks else "Not on Audius. Listen to the full song here:")
    say(chat_id, text, reply_markup={"inline_keyboard": rows})


def send_song(chat_id, track_id):
    t = audius(f"/tracks/{track_id}")
    with requests.get(f"{AUDIUS}/tracks/{track_id}/stream",
                      params={"app_name": "tg_music_bot"}, stream=True,
                      timeout=60) as r:
        r.raise_for_status()
        data = bytearray()
        for chunk in r.iter_content(256 * 1024):
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                say(chat_id, "This track is too big for Telegram.")
                return
    tg("sendAudio", chat_id=chat_id, title=t["title"], performer=t["user"]["name"],
       files={"audio": ("song.mp3", bytes(data), "audio/mpeg")})


def ask_ai(text):
    r = requests.post(
        f"{OLLAMA_URL}/api/chat",
        headers={"Authorization": f"Bearer {OLLAMA_KEY}"} if OLLAMA_KEY else {},
        json={"model": MODEL, "stream": False, "think": False,
              "messages": [{"role": "system", "content": PROMPT},
                           {"role": "user", "content": text}]},
        timeout=60)
    r.raise_for_status()
    return r.json()["message"]["content"].strip()


def handle(update):
    if "callback_query" in update:
        q = update["callback_query"]
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Loading...")
        send_song(q["message"]["chat"]["id"], q["data"])
        return
    msg = update.get("message", {})
    text = msg.get("text", "").strip()
    if not text:
        return
    chat_id = msg["chat"]["id"]
    if text.startswith("/"):
        say(chat_id, "Send me a song name, or ask me anything.")
    elif re.search(r"(instagram\.com|tiktok\.com|youtube\.com|youtu\.be)/", text, re.I):
        say(chat_id, "Sorry, I can't download videos from links.")
    elif not MODEL:
        search(chat_id, text)
    else:
        try:
            answer = ask_ai(text[:1000])
        except Exception as e:
            print("AI error:", e)
            search(chat_id, text)
            return
        if answer.upper().startswith("MUSIC:"):
            search(chat_id, answer[6:].strip() or text)
        else:
            clean = answer.replace("`", "").replace("**", "")
            clean = re.sub(r"(?m)^#+\s*", "", clean)
            say(chat_id, clean[:700] or "Please try again.")


def safe_handle(update):
    try:
        handle(update)
    except Exception as e:
        print("Error:", str(e).replace(TOKEN, "***"))


app = Flask(__name__)
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()


@app.get("/")
def home():
    return "Bot is online"


@app.post("/webhook")
def webhook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return "Forbidden", 403
    # Answer Telegram at once; do the slow work in the background
    threading.Thread(target=safe_handle, args=(request.get_json(),), daemon=True).start()
    return "OK"


# Render sets RENDER_EXTERNAL_URL automatically
if os.getenv("RENDER_EXTERNAL_URL"):
    tg("setWebhook", url=os.environ["RENDER_EXTERNAL_URL"] + "/webhook",
       secret_token=SECRET)
