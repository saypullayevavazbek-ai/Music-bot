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
OLLAMA_KEY = os.getenv("OLLAMA_API_KEY")
OLLAMA_URL = os.getenv("OLLAMA_URL", "https://ollama.com" if OLLAMA_KEY else "")
MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:397b")
MAX_BYTES = 45 * 1024 * 1024  # Telegram bot upload limit is 50 MB

PROMPT = (
    "You are a friendly helper inside a Telegram music bot. "
    "If the user wants a song or artist (including just a name or title), "
    "reply with exactly: MUSIC: <search words>. "
    "Otherwise answer briefly in the user's language, in plain text, "
    "under 80 words. No headings, no code, no markdown. Never quote song lyrics."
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


def ask_ai(text, system=PROMPT):
    r = requests.post(
        f"{OLLAMA_URL}/api/chat",
        headers={"Authorization": f"Bearer {OLLAMA_KEY}"} if OLLAMA_KEY else {},
        json={"model": MODEL, "stream": False, "think": False,
              "messages": [{"role": "system", "content": system},
                           {"role": "user", "content": text}]},
        timeout=60)
    r.raise_for_status()
    return r.json()["message"]["content"].strip()


BASE = ("You are a music assistant in Telegram. Answer in the user's language, "
        "in plain text, under 80 words, without headings or code. "
        "Never quote song lyrics. Say so if you are not sure. ")

# command: (menu description, question to the user, AI instruction)
SKILLS = {
    "assistant": ("Ask me anything", "What can I help you with?", ""),
    "findsong": ("Find a song from a description", "Describe the song or type the words you remember.",
                 "Name up to 3 likely songs with their artists."),
    "recommend": ("Get song ideas", "What do you like?", "Recommend 5 songs with artists."),
    "mood": ("Music for your mood", "How do you feel?", "Suggest 5 songs for this mood."),
    "similar": ("Find similar songs", "Which song or artist?", "Suggest 5 similar songs."),
    "artist": ("About an artist", "Which artist?", "Describe this artist briefly."),
    "meaning": ("What a song is about", "Which song and artist?",
                "Explain the themes of this song in your own words."),
    "playlist": ("Make a playlist", "What is the playlist for?", "List 10 songs with artists."),
}
OTHER = {"start": "Start the bot", "search": "Find a song by name",
         "help": "All commands", "about": "Where music comes from",
         "cancel": "Stop the current command"}
MENU = {**{k: v[0] for k, v in SKILLS.items()}, **OTHER}
HELP = "Send a song name, or use:\n" + "\n".join(f"/{k} - {v}" for k, v in MENU.items())
GREETINGS = {"hi", "hello", "hey", "salom", "assalomu alaykum", "привет"}
pending = {}  # chat_id -> command waiting for text


def clean(answer):
    answer = answer.replace("`", "").replace("**", "")
    return re.sub(r"(?m)^#+\s*", "", answer)[:900] or "Please try again."


def chat(chat_id, text, skill=None):
    if not OLLAMA_URL:
        say(chat_id, "The AI is not connected yet. You can still use /search.")
        return
    system = BASE + SKILLS[skill][2] if skill else PROMPT
    try:
        answer = ask_ai(text[:1000], system)
    except Exception as e:
        print("AI error:", e)
        say(chat_id, "The AI is unavailable right now. You can still use /search.")
        return
    if answer.upper().startswith("MUSIC:"):
        search(chat_id, answer[6:].strip() or text)
    else:
        say(chat_id, clean(answer))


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
        first, _, rest = text.partition(" ")
        command = first[1:].split("@")[0].lower()
        rest = rest.strip()
        pending.pop(chat_id, None)
        if command == "search" or command in SKILLS:
            if not rest:
                pending[chat_id] = command
                say(chat_id, SKILLS[command][1] if command in SKILLS else "Which song?")
            elif command == "search":
                search(chat_id, rest)
            else:
                chat(chat_id, rest, command)
        elif command == "about":
            say(chat_id, "Full songs come from Audius. For famous originals, "
                         "use the YouTube Music or Spotify buttons.")
        elif command == "cancel":
            say(chat_id, "Cancelled.")
        else:
            say(chat_id, HELP)
        return
    if re.search(r"(instagram\.com|tiktok\.com|youtube\.com|youtu\.be)/", text, re.I):
        say(chat_id, "Sorry, I can't download videos from links.")
        return
    skill = pending.pop(chat_id, None)
    if skill == "search":
        search(chat_id, text)
    elif skill:
        chat(chat_id, text, skill)
    elif text.lower().strip("!. ") in GREETINGS:
        say(chat_id, "Hello! Send me a song name or type /help.")
    elif OLLAMA_URL:
        chat(chat_id, text)
    else:
        search(chat_id, text)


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
    # Builds the "/" menu automatically
    tg("setMyCommands", commands=[{"command": k, "description": v} for k, v in MENU.items()])
