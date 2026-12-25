"""Telegram music bot as a web service (webhook).

Build command: pip install flask gunicorn requests
Start command: gunicorn app:app
Environment variable: BOT_TOKEN
"""
import hashlib
import math
import os
import random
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
MAX_BYTES = 45 * 1024 * 1024  # Telegram bot upload limit is 50 MB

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


# Tiny neural net: one layer that learns which words mean which mood
TRAIN = {
    "happy": "happy glad great excited joy good fun sunny smile хорошо xursand",
    "sad": "sad cry lonely hurt miss broken down bad upset грустно xafa",
    "chill": "chill calm relax tired sleep study rain quiet stress спокойно",
    "energetic": "energy gym workout run party dance hype angry power fast",
    "romantic": "love romantic crush date heart kiss girlfriend boyfriend sevgi",
}
MOODS = list(TRAIN)
DATA = [(w, m) for m in MOODS for w in TRAIN[m].split()]
weights = {w: [0.0] * len(MOODS) for w, _ in DATA}


def predict(words):
    scores = [sum(weights[w][i] for w in words) for i in range(len(MOODS))]
    exps = [math.exp(x) for x in scores]
    return [e / sum(exps) for e in exps]


for _ in range(30):  # training
    for word, mood in DATA:
        for i, p in enumerate(predict([word])):
            weights[word][i] += 0.5 * ((MOODS[i] == mood) - p)


def find_mood(text):
    words = [w for w in re.findall(r"\w+", text.lower()) if w in weights]
    if not words:
        return None
    probs = predict(words)
    return MOODS[probs.index(max(probs))]


def show(chat_id, tracks, title, count=8):
    tracks = [t for t in tracks if t.get("is_streamable", True)
              and not t.get("is_stream_gated")]
    if not tracks:
        say(chat_id, "I found nothing. Try other words.")
        return
    tracks = random.sample(tracks, min(count, len(tracks)))
    rows = [[{"text": f"{t['user']['name']} - {t['title']}"[:64],
              "callback_data": t["id"]}] for t in tracks]
    say(chat_id, title, reply_markup={"inline_keyboard": rows})


ASK = {"mood": "How do you feel?", "recommend": "What style or artist do you like?",
       "playlist": "What is the playlist for?", "findsong": "Type the words you remember."}
pending = {}  # chat_id -> command waiting for text


def skill(chat_id, name, text):
    if name == "findsong":
        url = "https://www.google.com/search?q=" + quote_plus(text + " song lyrics")
        say(chat_id, "Tap to find the song from those words:",
            reply_markup={"inline_keyboard": [[{"text": "Search lyrics", "url": url}]]})
    elif name == "recommend":
        show(chat_id, audius("/tracks/search", query=text), "You might like these:", 5)
    else:
        mood = find_mood(text)
        query = mood or text
        title = f"Songs for a {mood} mood:" if mood else "Here are some songs:"
        show(chat_id, audius("/tracks/search", query=query), title,
             10 if name == "playlist" else 5)


MENU = {"start": "Start the bot", "search": "Find a song",
        "mood": "Songs for how you feel", "recommend": "Song ideas",
        "playlist": "10 songs for any occasion", "findsong": "Find a song by its words",
        "help": "All commands", "about": "Where music comes from"}
HELP = "Send a song or artist name, or use:\n" + "\n".join(
    f"/{k} - {v}" for k, v in MENU.items())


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
        command = first.split("@")[0].lower()
        pending.pop(chat_id, None)
        if command[1:] in ASK:
            if rest.strip():
                skill(chat_id, command[1:], rest.strip())
            else:
                pending[chat_id] = command[1:]
                say(chat_id, ASK[command[1:]])
            return
        if command == "/search" and rest.strip():
            search(chat_id, rest.strip())
        elif command == "/search":
            say(chat_id, "Type it like this: /search Last Christmas")
        elif command == "/about":
            say(chat_id, "Full songs come from Audius. For famous originals, "
                         "use the YouTube Music or Spotify buttons.")
        else:
            say(chat_id, HELP)
    elif chat_id in pending:
        skill(chat_id, pending.pop(chat_id), text)
    elif re.search(r"(instagram\.com|tiktok\.com|youtube\.com|youtu\.be)/", text, re.I):
        say(chat_id, "Sorry, I can't download videos from links.")
    elif text.lower().strip("!. ") in {"hi", "hello", "hey", "salom", "привет"}:
        say(chat_id, "Hello! Send me a song name.")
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
