"""Telegram music bot as a web service (webhook).

Build command: pip install flask gunicorn requests
Start command: gunicorn app:app
Environment variable: BOT_TOKEN
"""
import hashlib
import os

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


def itunes(endpoint, **params):
    r = requests.get(f"https://itunes.apple.com/{endpoint}", params=params, timeout=15)
    r.raise_for_status()
    return [t for t in r.json()["results"] if t.get("previewUrl")]


def search(chat_id, query):
    tracks = itunes("search", term=query, media="music", entity="song", limit=10)
    if not tracks:
        tg("sendMessage", chat_id=chat_id, text="Nothing found. Try another name.")
        return
    buttons = [[{"text": f"{t['artistName']} - {t['trackName']}",
                 "callback_data": str(t["trackId"])}] for t in tracks]
    tg("sendMessage", chat_id=chat_id, text="Choose a song:",
       reply_markup={"inline_keyboard": buttons})


def send_song(chat_id, track_id):
    tracks = itunes("lookup", id=track_id)
    if not tracks:
        tg("sendMessage", chat_id=chat_id, text="That song is unavailable.")
        return
    t = tracks[0]
    audio = requests.get(t["previewUrl"], timeout=30)
    audio.raise_for_status()
    tg("sendAudio", chat_id=chat_id, title=t["trackName"], performer=t["artistName"],
       caption=f"30s preview. Full song:\n{t['trackViewUrl']}",
       files={"audio": (f"{track_id}.m4a", audio.content, "audio/mp4")})


def handle(update):
    if "callback_query" in update:
        q = update["callback_query"]
        tg("answerCallbackQuery", callback_query_id=q["id"])
        send_song(q["message"]["chat"]["id"], q["data"])
        return
    msg = update.get("message", {})
    text = msg.get("text", "").strip()
    if not text:
        return
    chat_id = msg["chat"]["id"]
    if text.startswith("/"):
        tg("sendMessage", chat_id=chat_id, text="Send me a song or artist name.")
    else:
        search(chat_id, text)


app = Flask(__name__)
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()


@app.get("/")
def home():
    return "Bot is online"


@app.post("/webhook")
def webhook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return "Forbidden", 403
    try:
        handle(request.get_json())
    except Exception as e:
        print("Error:", str(e).replace(TOKEN, "***"))
    return "OK"


# Render sets RENDER_EXTERNAL_URL automatically
if os.getenv("RENDER_EXTERNAL_URL"):
    tg("setWebhook", url=os.environ["RENDER_EXTERNAL_URL"] + "/webhook",
       secret_token=SECRET)
