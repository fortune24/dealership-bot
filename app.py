"""
WhatsApp business bot with a knowledge base (Meta WhatsApp Cloud API + Flask + Claude).

Built for car dealerships, but works for any business: just change the files
in the knowledge folder.

- Menu: view cars, book a test drive, location & hours, talk to a salesperson
- Any other question is answered by AI using ONLY the knowledge base
- Test-drive requests and human hand-offs are forwarded to the owner's WhatsApp
"""
import csv
import glob
import os

import requests
from flask import Flask, request

# ---------- Settings (set these as environment variables) ----------
WHATSAPP_TOKEN = os.environ["WHATSAPP_TOKEN"]
PHONE_NUMBER_ID = os.environ["PHONE_NUMBER_ID"]
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "my-verify-token")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "Our Dealership")
OWNER_NUMBER = os.environ.get("OWNER_NUMBER")  # e.g. 2348012345678 (no +)
KNOWLEDGE_DIR = os.environ.get("KNOWLEDGE_DIR", "knowledge")

AI_INSTRUCTIONS = os.environ.get(
    "AI_INSTRUCTIONS",
    f"You are the WhatsApp assistant for {BUSINESS_NAME}. Answer customers' "
    "questions using ONLY the knowledge base below. If the answer is not in it, "
    "say you're not sure and offer to connect them with a salesperson (reply 4). "
    "Never invent cars, prices, discounts or promises. Keep replies short and "
    "friendly for a phone screen. When a customer is interested in a car, "
    "suggest booking a test drive (reply 2).",
)

GRAPH_URL = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"

app = Flask(__name__)
history = {}  # phone -> recent messages, so the AI remembers the chat
state = {}    # phone -> "booking" while we wait for test-drive details

MENU = (
    f"👋 Welcome to *{BUSINESS_NAME}*!\n\n"
    "Reply with a number:\n"
    "1️⃣ View available cars\n"
    "2️⃣ Book a test drive\n"
    "3️⃣ Location & opening hours\n"
    "4️⃣ Talk to a salesperson\n\n"
    "Or just ask me anything, e.g. _Do you have a Camry under 15 million?_"
)


# ---------- Knowledge base ----------
def load_knowledge():
    """Read every .md, .txt and .csv file in the knowledge folder."""
    parts = []
    for path in sorted(glob.glob(os.path.join(KNOWLEDGE_DIR, "*"))):
        if path.endswith((".md", ".txt", ".csv")):
            with open(path, encoding="utf-8") as f:
                parts.append(f"### {os.path.basename(path)}\n{f.read()}")
    return "\n\n".join(parts) or "(The knowledge base is empty.)"


def load_cars():
    path = os.path.join(KNOWLEDGE_DIR, "cars.csv")
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [c for c in csv.DictReader(f)
                if c.get("status", "").strip().lower() != "sold"]


def cars_list():
    cars = load_cars()
    if not cars:
        return "Our car list is being updated. Ask me about any car you're looking for!"
    lines = [
        f"{i}. *{c['year']} {c['make']} {c['model']}* – {c['price']}\n"
        f"   {c['mileage']} · {c['transmission']} · {c['color']}"
        for i, c in enumerate(cars[:15], 1)
    ]
    return ("🚗 *Available cars:*\n\n" + "\n".join(lines)
            + "\n\nAsk me about any of these, or reply *2* to book a test drive.")


# ---------- WhatsApp + AI ----------
def send_text(to, body):
    r = requests.post(
        GRAPH_URL,
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
        json={"messaging_product": "whatsapp", "to": to,
              "type": "text", "text": {"body": body[:4000]}},
        timeout=15,
    )
    if r.status_code >= 400:
        print("WhatsApp send error:", r.text)


def notify_owner(text):
    if OWNER_NUMBER:
        send_text(OWNER_NUMBER, text)


def ask_ai(user, text):
    if not ANTHROPIC_API_KEY:
        return "I can't answer free-text questions yet. Type *menu* for options."
    msgs = history.setdefault(user, [])
    msgs.append({"role": "user", "content": text})
    del msgs[:-10]
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_API_KEY,
                     "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={
                "model": "claude-haiku-5-5",
                "max_tokens": 500,
                "system": AI_INSTRUCTIONS
                + "\n\n=== KNOWLEDGE BASE ===\n" + load_knowledge(),
                "messages": msgs,
            },
            timeout=30,
        )
        r.raise_for_status()
        reply = r.json()["content"][0]["text"]
    except Exception as e:
        print("AI error:", e)
        msgs.pop()  # drop the unanswered question
        return "Sorry, I couldn't answer that right now. Reply *4* to reach a salesperson."
    msgs.append({"role": "assistant", "content": reply})
    return reply


def make_reply(user, name, text):
    key = text.strip().lower()

    if state.get(user) == "booking":
        state.pop(user)
        notify_owner(f"🚗 *New test drive request*\nFrom: {name} (+{user})\n\n{text}")
        return ("✅ Thank you! Your test drive request has been sent. "
                "A salesperson will confirm with you shortly.")

    if key in ("hi", "hello", "hey", "menu", "start"):
        return MENU
    if key == "1":
        return cars_list()
    if key == "2":
        state[user] = "booking"
        return ("Great choice! 🙌 Please send in *one message*:\n"
                "• Your name\n• The car you'd like to test drive\n"
                "• Your preferred day and time")
    if key == "3":
        return ask_ai(user, "Where are you located and what are your opening hours?")
    if key == "4":
        notify_owner(f"🙋 {name} (+{user}) wants to talk to a salesperson.")
        return "👍 A salesperson has been notified and will message you shortly."
    return ask_ai(user, text)


# ---------- Webhook ----------
@app.get("/webhook")
def verify():
    if (request.args.get("hub.mode") == "subscribe"
            and request.args.get("hub.verify_token") == VERIFY_TOKEN):
        return request.args.get("hub.challenge"), 200
    return "Verification failed", 403


@app.post("/webhook")
def incoming():
    data = request.get_json(silent=True) or {}
    try:
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                names = {c.get("wa_id"): c.get("profile", {}).get("name", "Customer")
                         for c in value.get("contacts", [])}
                for msg in value.get("messages", []):
                    sender = msg["from"]
                    name = names.get(sender, "Customer")
                    if msg.get("type") == "text":
                        send_text(sender, make_reply(sender, name, msg["text"]["body"]))
                    else:
                        send_text(sender, "I can only read text messages for now. Type *menu*.")
    except Exception as e:
        print("Error handling message:", e)
    return "ok", 200


@app.get("/")
def home():
    return f"{BUSINESS_NAME} bot is running ✅"


PRIVACY_EMAIL = os.environ.get("PRIVACY_EMAIL", "your-email@example.com")


@app.get("/privacy")
def privacy():
    """Privacy policy page (Meta requires a public link to publish the app)."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Privacy Policy - {BUSINESS_NAME}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:2rem auto;
padding:0 1rem;line-height:1.6;color:#222}}h1,h2{{line-height:1.25}}</style>
</head><body>
<h1>Privacy Policy</h1>
<p>Last updated: December 2026</p>
<p>This policy explains how {BUSINESS_NAME} ("we", "us") handles information when
you chat with our WhatsApp assistant.</p>

<h2>What we collect</h2>
<ul>
<li>Your WhatsApp phone number and the name on your WhatsApp profile.</li>
<li>The messages you send to us, and our replies.</li>
<li>Details you choose to give us, such as a car you are interested in or a
preferred test-drive time.</li>
</ul>

<h2>How we use it</h2>
<ul>
<li>To answer your questions about our cars, prices, financing and services.</li>
<li>To arrange test drives and let a salesperson contact you.</li>
<li>To keep the assistant working and to improve our service.</li>
</ul>

<h2>Who we share it with</h2>
<ul>
<li><b>WhatsApp / Meta</b>, which delivers the messages.</li>
<li><b>Anthropic</b>, whose AI service generates the automatic replies. Your
message text is sent to it for that purpose.</li>
<li><b>Our hosting provider</b>, which runs the assistant.</li>
<li>Our own staff, when you request a test drive or ask to speak to a salesperson.</li>
</ul>
<p>We do not sell your personal information.</p>

<h2>How long we keep it</h2>
<p>The assistant keeps only a short memory of your recent messages so it can
follow the conversation. Details sent to our staff, such as test-drive requests,
are kept for as long as needed to serve you.</p>

<h2>Your choices</h2>
<p>You can stop chatting at any time. To ask us to delete your information,
email us at the address below.</p>

<h2>Contact</h2>
<p>{BUSINESS_NAME}<br>Email: {PRIVACY_EMAIL}</p>
</body></html>"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
