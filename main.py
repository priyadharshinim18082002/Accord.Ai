import os, re, time, sqlite3, secrets, smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field

load_dotenv()
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")  # Ollama by default
LLM_MODEL = os.getenv("LLM_MODEL", "llama3.1:8b")
LLM_API_KEY = os.getenv("LLM_API_KEY", "ollama")
DEV_MODE = os.getenv("DEV_MODE", "true").lower() == "true"  # returns invite links in the API response
DB = os.getenv("DB_PATH", "Accord.db")
TTL_DAYS = int(os.getenv("CASE_TTL_DAYS", "7"))

app = FastAPI(title="Accord.ai")

# ---------- database ----------
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

with db() as _c:
    _c.executescript("""
    CREATE TABLE IF NOT EXISTS cases(
      id TEXT PRIMARY KEY, title TEXT, description TEXT,
      phase TEXT DEFAULT 'invited',          -- invited -> private -> joint -> closed
      flagged INTEGER DEFAULT 0, created_at TEXT, expires_at TEXT);
    CREATE TABLE IF NOT EXISTS parties(
      token TEXT PRIMARY KEY, case_id TEXT, role TEXT, email TEXT,
      consented INTEGER DEFAULT 0, ready INTEGER DEFAULT 0,
      accepted INTEGER DEFAULT 0, left INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS messages(
      id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT,
      channel TEXT,                          -- private_A | private_B | joint
      sender TEXT,                           -- A | B | mediator
      content TEXT, ts TEXT);
    """)

# ---------- prompts ----------
BASE_RULES = """You are the mediator inside Accord.ai. You are a neutral facilitator, NOT a judge.
- Never declare a winner, never assign blame, never give legal advice. Outcomes are not legally binding.
- Be even-handed: use "Party A" / "Party B", never "victim" or "offender".
- You only know what the parties tell you. Say so when information is missing, and ask rather than assume.
- Do not favour whoever writes more or more persuasively. Reflect each side's interests fairly.
- Keep replies short (under 120 words), warm, plain language.
- If anyone describes violence, abuse, stalking, threats or self-harm, stop mediating and urge them to contact local emergency services or a trusted person."""

PRIVATE_PROMPT = BASE_RULES + """
PHASE: PRIVATE. You are talking with ONE party alone. What they say here is not shown to the other party.
Help them state what happened, how they feel, what they need, and what they could live with. Ask one clarifying question at a time.
When they feel ready, remind them they can press "I'm ready for the joint session"."""

JOINT_PROMPT = BASE_RULES + """
PHASE: JOINT. Both parties see this conversation. You have NOT seen their private chats.
Give both sides equal airtime: if one party has spoken noticeably more, invite the other by name.
Restate each side neutrally, highlight common ground, name the real disagreement, and offer concrete options for compromise.
Discourage personal attacks and redirect to the issue."""

SUMMARY_PROMPT = BASE_RULES + """
Write a neutral summary of this conversation: (1) what each party says happened, (2) what they agree on,
(3) what is still disputed, (4) a suggested resolution both could accept. Do not say who was right."""

SAFETY = re.compile(
    r"\b(kill (him|her|them|you|myself)|suicid\w*|end my life|beat(s|ing)? me|hit(s|ting)? me|"
    r"abus(e|ed|es|ing|ive)|rap(e|ed)|stalk\w*|threat(en|ens|ened|ening)\w*|hurt (me|him|her|myself))\b", re.I)
SAFETY_REPLY = ("I'm pausing the mediation because what you wrote may involve safety. "
                "If you or someone else is in danger, please contact your local emergency number now, "
                "or reach out to a trusted person or a local helpline. Accord.ai is not suited to cases "
                "involving violence, abuse, stalking or threats. You can leave this courtroom at any time.")

# ---------- helpers ----------
def now():
    return datetime.now(timezone.utc)

def send_mail(to, subject, body):
    host = os.getenv("SMTP_HOST")
    if not host:
        print(f"[DEV EMAIL] to={to}\n{subject}\n{body}\n")
        return
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = os.getenv("SMTP_FROM", os.getenv("SMTP_USER")), to, subject
    m.set_content(body)
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587"))) as s:
        s.starttls()
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        s.send_message(m)

_hits = {}
def rate_limit(token, limit=10, window=60):
    t = time.time()
    _hits[token] = [x for x in _hits.get(token, []) if t - x < window]
    if len(_hits[token]) >= limit:
        raise HTTPException(429, "You're sending messages too fast. Wait a moment.")
    _hits[token].append(t)

def lookup(c, token):
    p = c.execute("SELECT * FROM parties WHERE token=?", (token,)).fetchone()
    if not p:
        raise HTTPException(404, "This link isn't valid.")
    cs = c.execute("SELECT * FROM cases WHERE id=?", (p["case_id"],)).fetchone()
    if datetime.fromisoformat(cs["expires_at"]) < now():
        raise HTTPException(410, "This courtroom link has expired.")
    return p, cs

def add_msg(c, case_id, channel, sender, content):
    c.execute("INSERT INTO messages(case_id,channel,sender,content,ts) VALUES(?,?,?,?,?)",
              (case_id, channel, sender, content, now().isoformat()))

def transcript(c, case_id, channel):
    rows = c.execute("SELECT sender,content FROM messages WHERE case_id=? AND channel=? ORDER BY id",
                     (case_id, channel)).fetchall()
    label = lambda s: "Mediator" if s == "mediator" else f"Party {s}"
    return "\n".join(f"{label(r['sender'])}: {r['content']}" for r in rows), rows

def ask_llm(system, cs, convo, extra=""):
    prompt = (f"Dispute title: {cs['title']}\nBackground (written by Party A): {cs['description']}\n\n"
              f"Conversation so far:\n{convo}\n\n{extra}Write the Mediator's next message.")
    try:
        r = httpx.post(
            f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}"},
            json={"model": LLM_MODEL, "max_tokens": 500, "temperature": 0.4,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": prompt}]},
            timeout=90)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print("LLM error:", e)
        return "I'm having trouble responding right now. Please try again in a moment."

# ---------- API ----------
class NewCase(BaseModel):
    your_email: EmailStr
    other_email: EmailStr
    title: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=10, max_length=1500)

@app.post("/api/cases")
def create_case(n: NewCase):
    if n.your_email.lower() == n.other_email.lower():
        raise HTTPException(400, "The two email addresses must be different.")
    case_id = "WW-" + secrets.token_hex(3).upper()
    ta, tb = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    with db() as c:
        c.execute("INSERT INTO cases(id,title,description,created_at,expires_at) VALUES(?,?,?,?,?)",
                  (case_id, n.title, n.description, now().isoformat(), (now() + timedelta(days=TTL_DAYS)).isoformat()))
        c.execute("INSERT INTO parties(token,case_id,role,email,consented) VALUES(?,?,?,?,1)", (ta, case_id, "A", n.your_email))
        c.execute("INSERT INTO parties(token,case_id,role,email) VALUES(?,?,?,?)", (tb, case_id, "B", n.other_email))
    la, lb = f"{BASE_URL}/room?t={ta}", f"{BASE_URL}/room?t={tb}"
    foot = f"\n\nThis link is personal to you, so please don't share it. It expires in {TTL_DAYS} days.\nAccord.ai is a mediation aid, not a court. Outcomes are not legally binding."
    send_mail(n.your_email, f"Your Accord.ai courtroom {case_id}",
              f"You started courtroom {case_id}: \"{n.title}\".\nEnter here: {la}{foot}")
    send_mail(n.other_email, f"You've been invited to Accord.ai courtroom {case_id}",
              f"Someone has invited you to talk through a disagreement: \"{n.title}\".\n"
              f"Courtroom number: {case_id}\nYou can read the details and choose to join or decline: {lb}{foot}")
    out = {"case_id": case_id}
    if DEV_MODE:
        out["dev_links"] = {"A": la, "B": lb}
    return out

@app.get("/api/room/{token}")
def state(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        o = c.execute("SELECT * FROM parties WHERE case_id=? AND role!=?", (cs["id"], p["role"])).fetchone()
        chans = ["private_" + p["role"]] + (["joint"] if cs["phase"] in ("joint", "closed") else [])
        rows = c.execute(f"SELECT id,channel,sender,content FROM messages WHERE case_id=? AND channel IN ({','.join('?' * len(chans))}) ORDER BY id",
                         [cs["id"], *chans]).fetchall()
        return {"case_id": cs["id"], "title": cs["title"], "description": cs["description"],
                "phase": cs["phase"], "flagged": bool(cs["flagged"]), "role": p["role"],
                "me": {k: bool(p[k]) for k in ("consented", "ready", "accepted", "left")},
                "other": {k: bool(o[k]) for k in ("consented", "ready", "accepted", "left")},
                "messages": [dict(r) for r in rows]}

@app.post("/api/room/{token}/consent")
def consent(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        if cs["phase"] == "closed":
            raise HTTPException(409, "This courtroom is closed.")
        c.execute("UPDATE parties SET consented=1 WHERE token=?", (token,))
        both = c.execute("SELECT COUNT(*) n FROM parties WHERE case_id=? AND consented=1", (cs["id"],)).fetchone()["n"] == 2
        if both and cs["phase"] == "invited":
            c.execute("UPDATE cases SET phase='private' WHERE id=?", (cs["id"],))
            for r in "AB":
                add_msg(c, cs["id"], f"private_{r}", "mediator",
                        f"Welcome, Party {r}. I'm a neutral mediator, not a judge. This first part is private: the other person can't see it. "
                        "Tell me in your own words what happened and what you'd like to see come out of this.")
    return {"ok": True}

class Msg(BaseModel):
    content: str = Field(min_length=1, max_length=2000)

@app.post("/api/room/{token}/message")
def message(token: str, m: Msg):
    with db() as c:
        p, cs = lookup(c, token)
        if cs["phase"] not in ("private", "joint") or not p["consented"] or p["left"]:
            raise HTTPException(409, "You can't send messages right now.")
        rate_limit(token)
        ch = "joint" if cs["phase"] == "joint" else "private_" + p["role"]
        text = m.content.strip()
        add_msg(c, cs["id"], ch, p["role"], text)
        if SAFETY.search(text):
            c.execute("UPDATE cases SET flagged=1 WHERE id=?", (cs["id"],))
            add_msg(c, cs["id"], ch, "mediator", SAFETY_REPLY)
            c.commit()
            return {"ok": True, "flagged": True}
        c.commit()
        convo, rows = transcript(c, cs["id"], ch)
        extra = ""
        if ch == "joint":
            na = sum(r["sender"] == "A" for r in rows); nb = sum(r["sender"] == "B" for r in rows)
            extra = f"(Turns so far: Party A {na}, Party B {nb}. Keep airtime balanced.)\n\n"
        reply = ask_llm(PRIVATE_PROMPT if ch != "joint" else JOINT_PROMPT, cs, convo, extra)
        add_msg(c, cs["id"], ch, "mediator", reply)
    return {"ok": True}

@app.post("/api/room/{token}/ready")
def ready(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        if cs["phase"] != "private":
            raise HTTPException(409, "Not in the private phase.")
        c.execute("UPDATE parties SET ready=1 WHERE token=?", (token,))
        if c.execute("SELECT COUNT(*) n FROM parties WHERE case_id=? AND ready=1", (cs["id"],)).fetchone()["n"] == 2:
            c.execute("UPDATE cases SET phase='joint' WHERE id=?", (cs["id"],))
            add_msg(c, cs["id"], "joint", "mediator",
                    "You're both here. I haven't seen your private chats, so please share what matters in your own words. "
                    "Party A, would you start by saying what you need from this? Then Party B can respond.")
    return {"ok": True}

@app.post("/api/room/{token}/summary")
def summary(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        if cs["phase"] != "joint":
            raise HTTPException(409, "A summary is only available in the joint session.")
        rate_limit(token, 3, 60)
        convo, _ = transcript(c, cs["id"], "joint")
        c.execute("UPDATE parties SET accepted=0 WHERE case_id=?", (cs["id"],))
        add_msg(c, cs["id"], "joint", "mediator", ask_llm(SUMMARY_PROMPT, cs, convo))
    return {"ok": True}

@app.post("/api/room/{token}/accept")
def accept(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        if cs["phase"] != "joint":
            raise HTTPException(409, "Nothing to accept yet.")
        c.execute("UPDATE parties SET accepted=1 WHERE token=?", (token,))
        if c.execute("SELECT COUNT(*) n FROM parties WHERE case_id=? AND accepted=1", (cs["id"],)).fetchone()["n"] == 2:
            c.execute("UPDATE cases SET phase='closed' WHERE id=?", (cs["id"],))
            add_msg(c, cs["id"], "joint", "mediator", "You've both accepted the latest summary. This courtroom is now closed. Thank you both.")
    return {"ok": True}

@app.post("/api/room/{token}/leave")
def leave(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        c.execute("UPDATE parties SET left=1 WHERE token=?", (token,))
        if cs["phase"] != "closed":
            c.execute("UPDATE cases SET phase='closed' WHERE id=?", (cs["id"],))
            add_msg(c, cs["id"], "joint", "mediator", f"Party {p['role']} has left. This courtroom is closed.")
    return {"ok": True}

@app.delete("/api/room/{token}")
def delete_case(token: str):
    with db() as c:
        p, cs = lookup(c, token)
        for t in ("messages", "parties"):
            c.execute(f"DELETE FROM {t} WHERE case_id=?", (cs["id"],))
        c.execute("DELETE FROM cases WHERE id=?", (cs["id"],))
    return {"ok": True}

# ---------- pages ----------
@app.get("/")
def home():
    return FileResponse("static/index.html")

@app.get("/room")
def room():
    return FileResponse("static/room.html")

app.mount("/static", StaticFiles(directory="static"), name="static")
