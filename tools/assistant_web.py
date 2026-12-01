"""Demo web app for the WhatsApp enquiry assistant: a chat page in the browser on top of
the same engine (tools/assistant_engine.py), with a panel to change the installer's
onboarding settings (whatsapp_assistant.md §9) and watch the lead fields fill in.

Usage:
  python tools/assistant_web.py [--installer demo] [--port 8000] [--host 127.0.0.1]
      [--now "2026-10-28 09:00"]   # fixed clock, for repeatable slots
      [--sheet]                     # also log each lead to the Google Sheet (log_assistant_lead.py)
  then open http://127.0.0.1:8000

--host 0.0.0.0 lets a phone on the same Wi-Fi open it (http://<this PC's IP>:8000).
Voice notes: hold the mic button. Browsers only allow the microphone on localhost or https,
so on a phone it needs an https tunnel; plain http://<IP> shows "Micro indisponible".
Photos (paperclip) are sent to the server, resized in the browser, and read as a STEG bill;
the installer's bill summary shows in the panel. Images are never saved to disk.
Needs GEMINI_API_KEY in .env. Conversations live in memory only (and .tmp/ logs).

Hosting (Render etc., see tools/build_demo_bundle.py), all optional, all from the environment:
  DEMO_USERS="user:password:role,user2:pass2:role"  HTTP Basic Auth; role admin (full page) or
                                                    client (chat + read-only lead card).
                                                    Required when --host is not local.
  DEMO_DAILY_CAP=30   customer messages per Tunis day, whole server (default 30 with DEMO_USERS)
  PORT, DEMO_INSTALLER, DEMO_SHEET=1  override --port, --installer, --sheet (host 0.0.0.0 if PORT set)
  LEADS_WEBHOOK_URL + LEADS_WEBHOOK_SECRET  sheet logging when hosted (Apps Script web app)
  (or ASSISTANT_LEADS_SHEET_ID + GOOGLE_SERVICE_ACCOUNT_FILE, gspread path)
  GET /healthz        no auth, answers "ok" (keep-awake ping)
"""
import argparse
import base64
import binascii
import copy
import hmac
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import assistant_engine as eng  # noqa: E402

PAGE = Path(__file__).resolve().parent / "assistant_web" / "index.html"
WAV_JS = PAGE.parent / "wav.js"
MAX_AUDIO_BYTES = 2_500_000  # 60 s of 16 kHz mono WAV is ~1.9 MB
MAX_IMAGE_BYTES = 2_500_000  # the page sends a JPEG resized to 1600 px, usually < 600 kB
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp")
MAX_BODY = {"/api/message": 3_500_000}  # base64 voice note or photo; other requests stay small
SETTINGS = list(eng.SETTING_DEFAULTS)
SESSIONS = {}  # id -> {"state", "settings", "lock"}
MAX_SESSIONS = 200


class App:
    installer, now, leads = "demo", None, None
    users = {}   # name -> (password, role); empty = no auth (local dev)
    cap = None   # customer messages per Tunis day, None = unlimited


CAP_MESSAGE = "Démo en pause pour aujourd'hui, elle reprend demain matin. Merci !"
ROLES = ("admin", "client")
USAGE = {"day": None, "count": 0}
USAGE_LOCK = threading.Lock()


def parse_users(raw):
    """DEMO_USERS "user:password:role,..." -> {user: (password, role)}. ValueError if malformed."""
    users = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        head, _, role = item.rpartition(":")
        name, _, password = head.partition(":")
        if not name or not password or role not in ROLES:
            raise ValueError("DEMO_USERS must look like user:password:role (role admin or client)")
        users[name] = (password, role)
    return users


def check_auth(header, users):
    """Role of the Basic Auth header's user, None if missing or wrong. Constant-time compare."""
    try:
        scheme, _, token = (header or "").partition(" ")
        if scheme.lower() != "basic":
            return None
        name, _, password = base64.b64decode(token.strip(), validate=True).decode("utf-8").partition(":")
    except (binascii.Error, ValueError):
        return None
    role = None
    for u, (pw, r) in users.items():  # no early exit: same work whichever user matches
        ok = hmac.compare_digest(u.encode(), name.encode()) & hmac.compare_digest(pw.encode(), password.encode())
        if ok:
            role = r
    return role


def avatar_path():
    """The installer's chat profile picture (installers/<id>.jpg), None when there is none."""
    path = eng.ASSISTANT / "installers" / f"{App.installer}.jpg"
    return path if path.is_file() else None


def tunis_day():
    return (datetime.now(timezone.utc) + timedelta(hours=1)).date().isoformat()


def take_message():
    """Count one customer message against today's cap. False when the cap is already reached."""
    if App.cap is None:
        return True
    with USAGE_LOCK:
        day = tunis_day()
        if USAGE["day"] != day:
            USAGE["day"], USAGE["count"] = day, 0
        if USAGE["count"] >= App.cap:
            return False
        USAGE["count"] += 1
        return True


def remaining():
    if App.cap is None:
        return None
    with USAGE_LOCK:
        used = USAGE["count"] if USAGE["day"] == tunis_day() else 0
    return max(App.cap - used, 0)


def log_lead(state):
    """Write the lead row in the background: the chat never waits for Google."""
    def run():
        try:
            App.leads.upsert(state)
        except BaseException as e:  # a Sheets problem (even sys.exit in sheets_client) must not break the chat
            print(f"WARNING: lead not written to the sheet: {type(e).__name__}: {e}", flush=True)
    threading.Thread(target=run, daemon=True).start()


def session(sid, create_with=None):
    if create_with is not None or sid not in SESSIONS:
        if len(SESSIONS) >= MAX_SESSIONS:
            SESSIONS.pop(next(iter(SESSIONS)))
        sid = uuid.uuid4().hex
        SESSIONS[sid] = {"state": eng.new_state(App.installer, customer=f"web:{sid[:8]}"),
                         "settings": create_with or {}, "lock": threading.Lock()}
    return sid, SESSIONS[sid]


def config_for(settings):
    cfg = eng.load_installer(App.installer)
    cfg.update({k: v for k, v in settings.items() if k in SETTINGS})
    return cfg


def decode_audio(data):
    """(bytes, mime) of a recorded voice note, None if the message has none. ValueError if bad."""
    if "audio" not in data:
        return None
    if data.get("mime") != "audio/wav":
        raise ValueError("audio must be audio/wav")
    try:
        audio = base64.b64decode(str(data["audio"]), validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError("audio is not base64") from e
    if len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("audio too large")
    return audio, "audio/wav"


def decode_image(data):
    """(bytes, mime) of a photo, None if the message has none. ValueError if bad."""
    if "image" not in data:
        return None
    if data.get("mime") not in IMAGE_TYPES:
        raise ValueError("image must be jpeg, png or webp")
    try:
        image = base64.b64decode(str(data["image"]), validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError("image is not base64") from e
    if len(image) > MAX_IMAGE_BYTES:
        raise ValueError("image too large")
    return image, data["mime"]


def lead(state):
    bill = state.get("bill")
    return {**{k: state[k] for k in ("fields", "status", "handoff", "handoff_reason")},
            "handoff_priority": state.get("handoff_priority"),
            "bill_summary": eng.bill_summary_text(bill) if bill else None}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # customer messages stay out of the console

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY.get(self.path, 20000):
            raise ValueError("body too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def authorize(self):
        """Role of the caller ("admin" when auth is off), or None after answering 401."""
        if not App.users:
            return "admin"
        role = check_auth(self.headers.get("Authorization"), App.users)
        if role is None:
            data = b'{"error": "authentication required"}'
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Scalqo demo", charset="UTF-8"')
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        return role

    def do_HEAD(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
        else:
            self.send_error(405)

    def do_GET(self):
        if self.path == "/healthz":  # no auth, no model, no sessions
            return self.send(200, b"ok", "text/plain; charset=utf-8")
        role = self.authorize()
        if role is None:
            return
        if self.path in ("/", "/index.html"):
            page = PAGE.read_bytes()
            if role == "client":
                page = page.replace(b"<body>", b'<body data-role="client">', 1)
            return self.send(200, page, "text/html; charset=utf-8")
        if self.path == "/wav.js":
            return self.send(200, WAV_JS.read_bytes(), "application/javascript; charset=utf-8")
        if self.path == "/avatar.jpg":  # installer logo, optional: installers/<id>.jpg
            path = avatar_path()
            if path:
                return self.send(200, path.read_bytes(), "image/jpeg")
        if self.path == "/api/config":
            cfg = eng.load_installer(App.installer)
            avatar = bool(avatar_path())
            if role == "client":
                return self.send(200, {"installer_name": cfg["installer_name"], "role": role, "avatar": avatar})
            return self.send(200, {"role": role, "remaining": remaining(), "installer_name": cfg["installer_name"],
                                   "avatar": avatar,
                                   "settings": {k: eng.setting(cfg, k) for k in SETTINGS},
                                   "sheet_url": App.leads.url if App.leads else None})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        role = self.authorize()
        if role is None:
            return
        try:
            data = self.body()
        except ValueError:
            return self.send(400, {"error": "bad request"})
        if self.path == "/api/reset":
            settings = {k: v for k, v in (data.get("settings") or {}).items() if k in SETTINGS}
            if settings and role != "admin":
                return self.send(403, {"error": "settings are admin only"})
            sid, s = session(None, create_with=settings)
            return self.send(200, {"session": sid, **lead(s["state"])})
        if self.path == "/api/message":
            sid, s = session(data.get("session"))
            kind = data.get("kind") if data.get("kind") in ("text", "image", "audio") else "text"
            text = str(data.get("text") or "")[:1000]
            if kind == "text" and not text.strip():
                return self.send(400, {"error": "empty message"})
            try:
                audio = decode_audio(data) if kind == "audio" else None
                image = decode_image(data) if kind == "image" else None
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            if not take_message():  # over the daily cap: fixed reply, no model call
                return self.send(200, {"session": sid, "reply": CAP_MESSAGE, "violations": [], "error": False,
                                       "seconds": 0, "options": [], "transcript": None, "remaining": 0,
                                       **lead(s["state"])})
            with s["lock"]:
                start = time.time()
                r = eng.handle_message(s["state"], text, config_for(s["settings"]), eng.load_templates(),
                                       now=App.now, kind=kind, audio=audio, image=image)
                if App.leads:
                    log_lead(copy.deepcopy(s["state"]))
            # numbered options of a "didn't understand" reply, shown as quick-reply buttons
            options = (eng.clarify_options(eng.load_templates(), r["script"])
                       if s["state"].get("clarify_sent") else {})
            return self.send(200, {"session": sid, "reply": r["reply"], "violations": r["violations"],
                                   "error": bool(r["error"]), "seconds": round(time.time() - start, 1),
                                   "options": [{"n": n, "label": l} for n, l in options.items()],
                                   "transcript": r["transcript"], "remaining": remaining(),
                                   **lead(s["state"])})
        self.send(404, {"error": "not found"})


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--installer", default="demo")
    p.add_argument("--host", default="0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--now", help='fixed "YYYY-MM-DD HH:MM" (Tunis time) for repeatable slots')
    p.add_argument("--sheet", action="store_true", help="log each lead to the Google Sheet")
    a = p.parse_args()
    a.installer = os.environ.get("DEMO_INSTALLER") or a.installer
    a.port = int(os.environ.get("PORT") or a.port)
    a.sheet = a.sheet or os.environ.get("DEMO_SHEET") == "1"
    try:
        App.users = parse_users(os.environ.get("DEMO_USERS"))
    except ValueError as e:
        sys.exit(f"ERROR: {e}")
    if not App.users and a.host not in ("127.0.0.1", "localhost"):
        sys.exit("ERROR: refusing to listen on a non-local host without DEMO_USERS (no login would protect the demo).")
    cap = os.environ.get("DEMO_DAILY_CAP")
    App.cap = int(cap) if cap else (30 if App.users else None)
    App.installer, App.now = a.installer, eng.parse_now(a.now)
    eng.load_installer(a.installer)  # fail fast on a wrong id
    if a.sheet:
        try:
            from log_assistant_lead import make_lead_log
            if App.users:
                # hosted: webhook (URL + secret) or an existing sheet id; never let the tool
                # create a new spreadsheet on its own
                hook = os.environ.get("LEADS_WEBHOOK_URL") and os.environ.get("LEADS_WEBHOOK_SECRET")
                if not hook and not os.environ.get("ASSISTANT_LEADS_SHEET_ID"):
                    raise RuntimeError("hosted sheet logging needs LEADS_WEBHOOK_URL + LEADS_WEBHOOK_SECRET "
                                       "(or ASSISTANT_LEADS_SHEET_ID)")
                if os.environ.get("LEADS_WEBHOOK_URL") and not hook:
                    raise RuntimeError("LEADS_WEBHOOK_SECRET is not set")
            App.leads = make_lead_log()
            print(f"Leads go to {App.leads.url}")
        except BaseException as e:  # the chat keeps working without the sheet
            App.leads = None
            print(f"WARNING: sheet logging disabled: {type(e).__name__}: {e}", flush=True)
    print(f"Assistant demo for '{a.installer}' on http://{a.host}:{a.port}  (Ctrl+C to stop)"
          + (f"  auth: {len(App.users)} user(s), cap {App.cap}/day" if App.users else ""))
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
