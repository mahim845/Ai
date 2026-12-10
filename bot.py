import os
import hmac
import hashlib
import sqlite3
import requests
import logging
from flask import Flask, request
from threading import Thread
from concurrent.futures import ThreadPoolExecutor

# ================= CONFIG =================

PAGE_ACCESS_TOKEN = os.getenv("PAGE_ACCESS_TOKEN", "")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
APP_SECRET = os.getenv("APP_SECRET", "")
ADMIN_IDS = set(filter(None, os.getenv("ADMIN_IDS", "").split(",")))

POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "")
POLLINATIONS_MODEL = os.getenv("POLLINATIONS_MODEL", "openai")

GRAPH_VERSION = os.getenv("GRAPH_VERSION", "vXX.X")

API_URL = f"https://graph.facebook.com/{GRAPH_VERSION}/me/messages"

app = Flask(__name__)
executor = ThreadPoolExecutor(max_workers=5)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("MAHIM_AI")

# ================= DATABASE =================

def db():
    return sqlite3.connect("mahim_ai.db", timeout=20)

def init_db():
    with db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            psid TEXT,
            role TEXT,
            message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)
        con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            psid TEXT PRIMARY KEY,
            first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

init_db()

def save_message(psid, role, message):
    with db() as con:
        con.execute(
            "INSERT INTO messages(psid, role, message) VALUES(?,?,?)",
            (psid, role, message)
        )

def get_history(psid):
    with db() as con:
        rows = con.execute(
            """SELECT role, message FROM messages
               WHERE psid=? ORDER BY id DESC LIMIT 10""",
            (psid,)
        ).fetchall()
    return [{"role": r, "content": m} for r, m in reversed(rows)]

# ================= AI =================

def generate_ai_reply(psid, user_message):
    history = get_history(psid)

    messages = [
        {
            "role": "system",
            "content": (
                "You are MAHIM AI, a helpful assistant. "
                "Reply naturally in the language used by the user. "
                "Support Bangla, English and Banglish. "
                "Keep replies clear and friendly."
            )
        }
    ] + history + [{"role": "user", "content": user_message}]

    try:
        response = requests.post(
            "https://gen.pollinations.ai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {POLLINATIONS_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": POLLINATIONS_MODEL,
                "messages": messages
            },
            timeout=45
        )
        response.raise_for_status()
        answer = response.json()["choices"][0]["message"]["content"]
        return answer.strip()

    except Exception:
        log.exception("AI request failed")
        return "দুঃখিত, এই মুহূর্তে AI response দিতে পারছি না। একটু পরে চেষ্টা করুন।"

# ================= MESSENGER =================

def send_message(psid, message):
    if not PAGE_ACCESS_TOKEN:
        log.error("PAGE_ACCESS_TOKEN missing")
        return

    try:
        response = requests.post(
            API_URL,
            params={"access_token": PAGE_ACCESS_TOKEN},
            json={
                "recipient": {"id": psid},
                "messaging_type": "RESPONSE",
                "message": {"text": message[:2000]}
            },
            timeout=20
        )
        response.raise_for_status()

    except Exception:
        log.exception("Messenger send failed")

def process_message(psid, text):
    text = text.strip()

    with db() as con:
        con.execute("INSERT OR IGNORE INTO users(psid) VALUES(?)", (psid,))

    if text.lower() == "/help":
        reply = (
            "🤖 MAHIM AI HELP\n\n"
            "/help - Help menu\n"
            "/myid - Show your ID\n"
            "/history - Recent chat history\n"
            "/stats - Admin statistics\n"
            "/pause - Pause AI (admin)\n"
            "/resume - Resume AI (admin)"
        )
        send_message(psid, reply)
        return

    if text.lower() == "/myid":
        send_message(psid, f"Your Messenger ID: {psid}")
        return

    if text.lower() == "/history":
        history = get_history(psid)
        if not history:
            send_message(psid, "No chat history found.")
        else:
            result = "\n".join(
                f"{x['role']}: {x['content'][:250]}"
                for x in history[-5:]
            )
            send_message(psid, result[:1900])
        return

    if text.lower() == "/stats":
        if psid not in ADMIN_IDS:
            send_message(psid, "⛔ Admin only command.")
            return

        with db() as con:
            users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            msgs = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

        send_message(psid, f"📊 MAHIM AI STATS\nUsers: {users}\nMessages: {msgs}")
        return

    if text.lower() in ("/pause", "/resume"):
        if psid not in ADMIN_IDS:
            send_message(psid, "⛔ Admin only command.")
            return

        with db() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            con.execute(
                "INSERT OR REPLACE INTO settings VALUES('paused', ?)",
                ("1" if text.lower() == "/pause" else "0",)
            )

        send_message(psid, "AI paused." if text.lower() == "/pause" else "AI resumed.")
        return

    with db() as con:
        row = con.execute(
            "SELECT value FROM settings WHERE key='paused'"
        ).fetchone()

    if row and row[0] == "1":
        return

    # Retrieve prior history, then save the new message once.
    save_message(psid, "user", text)
    answer = generate_ai_reply(psid, text)

    save_message(psid, "assistant", answer)

    footer = (
        "\n\n⚡ MAHIM AI\n"
        "👨‍💻 Developer: Mahim\n"
        "🔗 Facebook: https://www.facebook.com/share/154rMfZ3726/"
    )

    send_message(psid, answer + footer)

# ================= WEBHOOK =================

@app.route("/", methods=["GET"])
def home():
    return "MAHIM AI is running."

@app.route("/health", methods=["GET"])
def health():
    return {"status": "ok", "bot": "MAHIM AI"}

@app.route("/webhook", methods=["GET"])
def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge or "", 200

    return "Verification failed", 403

def valid_signature(raw_body):
    if not APP_SECRET:
        return False

    signature = request.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new(
        APP_SECRET.encode(),
        raw_body,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(signature, expected)

@app.route("/webhook", methods=["POST"])
def receive_webhook():
    raw = request.get_data()

    if not valid_signature(raw):
        return "Invalid signature", 403

    data = request.get_json(silent=True) or {}

    if data.get("object") != "page":
        return "Ignored", 200

    for entry in data.get("entry", []):
        for event in entry.get("messaging", []):
            sender = event.get("sender", {}).get("id")
            message = event.get("message", {})

            if not sender or not message:
                continue

            if message.get("is_echo") or message.get("is_deleted"):
                continue

            text = message.get("text", "")
            if text:
                executor.submit(process_message, sender, text)

    return "EVENT_RECEIVED", 200

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
