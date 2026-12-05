#!/usr/bin/env python3
"""
Setter — a native, zero-dependency agentic appointment-setting desk.

Pipeline:  Prospector -> Scorer -> Outreach writer -> Native booking page
  * Prospector : finds UK companies via the free Companies House API (or demo data)
  * Scorer     : Claude ranks each lead 0-100 on likelihood to buy, with a reason
                 (falls back to a heuristic if no ANTHROPIC_API_KEY is set)
  * Outreach   : Claude writes a personalised email with the lead's own booking link
                 (sends via any SMTP account, e.g. Gmail app password, if configured)
  * Booking    : built-in booking page, slot picker, clash-proof, .ics invite download

Python 3.9+ standard library only. No pip install, no paid SaaS.

Run:
    export ANTHROPIC_API_KEY=sk-ant-...        # optional, enables AI scoring/writing
    export CH_API_KEY=xxxxxxxx                 # optional, free key from developer.company-information.service.gov.uk
    export SMTP_USER=you@gmail.com SMTP_PASS=app-password   # optional, enables real sending
    python3 setter.py
    open http://localhost:8000
"""
import base64, datetime as dt, html, json, os, re, secrets, smtplib, sqlite3, threading
import urllib.parse, urllib.request
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

PORT = int(os.environ.get("PORT", 8000))
BASE_URL = os.environ.get("BASE_URL", f"http://localhost:{PORT}")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/London"))
MODEL = os.environ.get("MODEL", "claude-sonnet-5-5")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CH_KEY = os.environ.get("CH_API_KEY", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 465))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SENDER_NAME = os.environ.get("SENDER_NAME", "Mohammed")
XI_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
XI_AGENT = os.environ.get("ELEVENLABS_AGENT_ID", "")
XI_PHONE = os.environ.get("ELEVENLABS_PHONE_ID", "")   # agent_phone_number_id (Twilio number imported in ElevenLabs)
SLOT_MIN, DAY_START, DAY_END, DAYS_AHEAD = 30, 9, 17, 7

DB = sqlite3.connect(os.environ.get("DB_PATH", "setter.db"), check_same_thread=False)
DB.row_factory = sqlite3.Row
LOCK = threading.Lock()
STATE = {"running": False, "log": [], "offer": "our service"}

with LOCK:
    DB.executescript("""
    CREATE TABLE IF NOT EXISTS leads(
      id INTEGER PRIMARY KEY, company TEXT, number TEXT UNIQUE, incorporated TEXT,
      sic TEXT, address TEXT, contact TEXT, email TEXT, score INTEGER, reason TEXT,
      subject TEXT, body TEXT, token TEXT, status TEXT DEFAULT 'new');
    CREATE TABLE IF NOT EXISTS bookings(
      id INTEGER PRIMARY KEY, lead_id INTEGER, start TEXT UNIQUE, name TEXT,
      email TEXT, note TEXT, created TEXT);
    """)
    for col in ("phone", "call_id"):
        try:
            DB.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass


def log(msg):
    STATE["log"].append(f"{dt.datetime.now(TZ):%H:%M:%S}  {msg}")
    STATE["log"] = STATE["log"][-40:]


def q(sql, args=(), one=False):
    with LOCK:
        cur = DB.execute(sql, args)
        DB.commit()
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


# ---------------------------------------------------------------- Prospector
def http_json(url, headers=None, data=None):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def ch_get(path, params=None):
    url = "https://api.company-information.service.gov.uk" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    auth = base64.b64encode(f"{CH_KEY}:".encode()).decode()
    return http_json(url, {"Authorization": f"Basic {auth}"})


def prospect(sic, days_old, limit):
    if not CH_KEY:
        log("No CH_API_KEY - using demo leads")
        return DEMO_LEADS[:limit]
    since = (dt.date.today() - dt.timedelta(days=days_old)).isoformat()
    params = {"incorporated_from": since, "company_status": "active", "size": limit}
    if sic:
        params["sic_codes"] = sic
    items = ch_get("/advanced-search/companies", params).get("items", [])
    leads = []
    for it in items[:limit]:
        a = it.get("registered_office_address", {})
        contact = ""
        try:
            offs = ch_get(f"/company/{it['company_number']}/officers").get("items", [])
            d = next((o for o in offs if o.get("officer_role") == "director"
                      and not o.get("resigned_on")), None)
            if d:
                contact = d["name"]
        except Exception:
            pass
        leads.append({
            "company": it.get("company_name", ""), "number": it.get("company_number", ""),
            "incorporated": it.get("date_of_creation", ""),
            "sic": ",".join(it.get("sic_codes", [])),
            "address": ", ".join(filter(None, [a.get("locality"), a.get("postal_code")])),
            "contact": contact, "email": ""})
    log(f"Prospector found {len(leads)} companies")
    return leads


DEMO_LEADS = [
    {"company": "NORTHLIGHT ROASTERS LTD", "number": "DEMO0001", "incorporated": "2026-11-12",
     "sic": "56102", "address": "Leeds, LS1 4DY", "contact": "PATEL, Aisha", "email": ""},
    {"company": "KINETIC PHYSIO STUDIO LTD", "number": "DEMO0002", "incorporated": "2026-10-03",
     "sic": "86900", "address": "Manchester, M4 1HN", "contact": "OKAFOR, Daniel", "email": ""},
    {"company": "BRIGHTWAY LOGISTICS LIMITED", "number": "DEMO0003", "incorporated": "2026-09-21",
     "sic": "49410", "address": "Birmingham, B5 6RQ", "contact": "NOWAK, Piotr", "email": ""},
    {"company": "HALCYON DIGITAL LTD", "number": "DEMO0004", "incorporated": "2026-11-28",
     "sic": "62012", "address": "London, EC2A 3AY", "contact": "CHEN, Lucy", "email": ""},
    {"company": "FADE & CO BARBERS LTD", "number": "DEMO0005", "incorporated": "2026-08-14",
     "sic": "96020", "address": "Bristol, BS1 5TT", "contact": "AHMED, Yusuf", "email": ""},
    {"company": "ORBIT PROPERTY HOLDINGS LTD", "number": "DEMO0006", "incorporated": "2026-11-30",
     "sic": "68100", "address": "London, W1W 7LT", "contact": "HUGHES, Sarah", "email": ""},
    {"company": "GREENLEAF NURSERIES LTD", "number": "DEMO0007", "incorporated": "2026-07-02",
     "sic": "88910", "address": "Glasgow, G2 4JR", "contact": "MACLEOD, Fiona", "email": ""},
    {"company": "VECTOR AI LABS LTD", "number": "DEMO0008", "incorporated": "2026-11-19",
     "sic": "62020", "address": "Cambridge, CB2 1TN", "contact": "SINGH, Arjun", "email": ""},
]


# ---------------------------------------------------------------- Scorer + Outreach
def claude(prompt):
    body = json.dumps({"model": MODEL, "max_tokens": 4000,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    r = http_json("https://api.anthropic.com/v1/messages", {
        "x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
        "content-type": "application/json"}, body)
    return "".join(b.get("text", "") for b in r.get("content", []))


def score_batch(leads, offer):
    if not ANTHROPIC_KEY:
        return [heuristic(l, offer) for l in leads]
    prompt = f"""You are an elite B2B appointment setter for a UK business that sells:
"{offer}"

Score each lead 0-100 on how likely they are to book a call and buy, using company age,
SIC code (sector), location and anything else you can infer. Then write a short, specific,
non-spammy cold email (under 90 words) addressed to the director by first name, ending
with the literal placeholder {{BOOKING_LINK}}. Sign off as {SENDER_NAME}.

Leads (JSON): {json.dumps(leads)}

Reply with ONLY a JSON array, one object per lead, same order:
[{{"number": "...", "score": 0-100, "reason": "one line why", "subject": "...", "body": "..."}}]"""
    txt = claude(prompt)
    m = re.search(r"\[.*\]", txt, re.S)
    out = json.loads(m.group(0)) if m else []
    by_num = {o.get("number"): o for o in out}
    return [by_num.get(l["number"]) or heuristic(l, offer) for l in leads]


def heuristic(l, offer):
    try:
        age = (dt.date.today() - dt.date.fromisoformat(l["incorporated"])).days
    except Exception:
        age = 365
    score = max(20, 95 - age // 4)
    first = (l["contact"].split(",")[-1].strip().split(" ")[0].title() if l["contact"] else "there")
    return {"number": l["number"], "score": score,
            "reason": f"Incorporated {age} days ago - new firms are actively setting up suppliers",
            "subject": f"Quick idea for {l['company'].title()}",
            "body": (f"Hi {first},\n\nCongrats on launching {l['company'].title()}. We help new "
                     f"businesses with {offer}. Worth a 15-minute chat this week?\n\n"
                     f"Pick any time here: {{BOOKING_LINK}}\n\n{SENDER_NAME}")}


def run_agent(sic, days_old, limit, offer):
    STATE["running"] = True
    try:
        STATE["offer"] = offer
        log(f"Agent started: SIC={sic or 'any'}, last {days_old} days, offer='{offer}'")
        leads = prospect(sic, days_old, limit)
        for l in leads:
            q("""INSERT OR IGNORE INTO leads(company,number,incorporated,sic,address,contact,email,token)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (l["company"], l["number"], l["incorporated"], l["sic"], l["address"],
               l["contact"], l["email"], secrets.token_urlsafe(8)))
        for i in range(0, len(leads), 10):
            batch = leads[i:i + 10]
            log(f"Scoring leads {i + 1}-{i + len(batch)}")
            for r in score_batch(batch, offer):
                if not r:
                    continue
                row = q("SELECT token FROM leads WHERE number=?", (r["number"],), one=True)
                link = f"{BASE_URL}/book/{row['token']}" if row else ""
                q("UPDATE leads SET score=?,reason=?,subject=?,body=?,status='scored' WHERE number=?",
                  (int(r.get("score", 0)), r.get("reason", ""), r.get("subject", ""),
                   r.get("body", "").replace("{BOOKING_LINK}", link), r["number"]))
        log("Agent finished - leads ranked")
    except Exception as e:
        log(f"ERROR: {e}")
    finally:
        STATE["running"] = False


def send_email(lead, to):
    if not (SMTP_USER and SMTP_PASS):
        raise RuntimeError("Set SMTP_USER / SMTP_PASS to send")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = f"{SENDER_NAME} <{SMTP_USER}>", to, lead["subject"]
    msg.set_content(lead["body"])
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as s:
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)


def place_call(lead, phone):
    """Cold call via ElevenLabs agent over Twilio. The agent prompt can use
    {{first_name}}, {{company}}, {{offer}}, {{reason}}, {{booking_link}}, {{lead_token}}."""
    if not (XI_KEY and XI_AGENT and XI_PHONE):
        raise RuntimeError("Set ELEVENLABS_API_KEY, ELEVENLABS_AGENT_ID, ELEVENLABS_PHONE_ID")
    first = (lead["contact"].split(",")[-1].strip().split(" ")[0].title() if lead["contact"] else "there")
    body = json.dumps({
        "agent_id": XI_AGENT, "agent_phone_number_id": XI_PHONE, "to_number": phone,
        "conversation_initiation_client_data": {"dynamic_variables": {
            "first_name": first, "company": lead["company"].title(), "offer": STATE["offer"],
            "reason": lead["reason"] or "", "lead_token": lead["token"],
            "booking_link": f"{BASE_URL}/book/{lead['token']}"}}}).encode()
    return http_json("https://api.elevenlabs.io/v1/convai/twilio/outbound-call",
                     {"xi-api-key": XI_KEY, "content-type": "application/json"}, body)


def book_slot(lead, start, name, email, note=""):
    """Shared by the booking page and the voice agent's webhook tool. Returns error str or None."""
    if start not in {s.isoformat() for s in free_slots()}:
        return "slot not available"
    try:
        q("INSERT INTO bookings(lead_id,start,name,email,note,created) VALUES(?,?,?,?,?,?)",
          (lead["id"], start, name, email, note, dt.datetime.now(TZ).isoformat()))
    except sqlite3.IntegrityError:
        return "slot not available"
    q("UPDATE leads SET status='booked' WHERE id=?", (lead["id"],))
    log(f"BOOKED: {lead['company']} at {start[:16]}")
    return None


# ---------------------------------------------------------------- Booking
def free_slots():
    taken = {r["start"] for r in q("SELECT start FROM bookings")}
    now, out = dt.datetime.now(TZ), []
    for d in range(DAYS_AHEAD + 1):
        day = (now + dt.timedelta(days=d)).date()
        if day.weekday() >= 5:
            continue
        t = dt.datetime.combine(day, dt.time(DAY_START), TZ)
        while t.hour < DAY_END:
            if t > now + dt.timedelta(hours=2) and t.isoformat() not in taken:
                out.append(t)
            t += dt.timedelta(minutes=SLOT_MIN)
    return out


def ics(start, title, desc):
    s = dt.datetime.fromisoformat(start).astimezone(dt.timezone.utc)
    e = s + dt.timedelta(minutes=SLOT_MIN)
    f = "%Y%m%dT%H%M%SZ"
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Setter//EN\r\nBEGIN:VEVENT\r\n"
            f"UID:{secrets.token_hex(8)}@setter\r\nDTSTAMP:{dt.datetime.now(dt.timezone.utc):{f}}\r\n"
            f"DTSTART:{s:{f}}\r\nDTEND:{e:{f}}\r\nSUMMARY:{title}\r\nDESCRIPTION:{desc}\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n")


# ---------------------------------------------------------------- UI
CSS = """body{font:15px system-ui,sans-serif;margin:0;background:#0b0d12;color:#e7e9ee}
.w{max-width:1100px;margin:auto;padding:24px}h1{margin:0 0 4px}small,.m{color:#8a93a6}
.card{background:#141822;border:1px solid #232a38;border-radius:12px;padding:16px;margin:14px 0}
input,textarea,button{font:inherit;border-radius:8px;border:1px solid #2d3546;background:#0f131b;color:#e7e9ee;padding:8px}
button{background:#5b7cfa;border:0;cursor:pointer;font-weight:600}table{width:100%;border-collapse:collapse}
td,th{padding:8px;border-bottom:1px solid #232a38;vertical-align:top;text-align:left}
.s{font-weight:700;border-radius:6px;padding:2px 8px}.hi{background:#1f6f43}.md{background:#7a5c12}.lo{background:#5a2230}
pre{white-space:pre-wrap;margin:0;font:13px ui-monospace,monospace;color:#b9c1d3}
.slot{display:inline-block;margin:4px}.k{display:flex;gap:16px;flex-wrap:wrap}.k div{flex:1;min-width:140px}
.k b{font-size:28px;display:block}"""


def page(title, body, refresh=False):
    meta = '<meta http-equiv="refresh" content="2">' if refresh else ""
    return (f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'>{meta}<title>{title}</title>"
            f"<style>{CSS}</style></head><body><div class=w>{body}</div></body></html>")


def dashboard():
    e = html.escape
    leads = q("SELECT * FROM leads ORDER BY score DESC NULLS LAST, id DESC")
    booked = q("SELECT b.*, l.company FROM bookings b LEFT JOIN leads l ON l.id=b.lead_id ORDER BY start")
    n_sent = sum(1 for l in leads if l["status"] in ("sent", "booked"))
    kpi = (f"<div class='card k'><div><small>Leads</small><b>{len(leads)}</b></div>"
           f"<div><small>Hot (70+)</small><b>{sum(1 for l in leads if (l['score'] or 0) >= 70)}</b></div>"
           f"<div><small>Called</small><b>{sum(1 for l in leads if l['call_id'])}</b></div>"
           f"<div><small>Contacted</small><b>{n_sent}</b></div>"
           f"<div><small>Booked</small><b>{len(booked)}</b></div></div>")
    form = f"""<form class=card method=post action=/run>
      <b>Run the agent</b> <small>{'AI' if ANTHROPIC_KEY else 'heuristic'} scoring ·
      {'Companies House live' if CH_KEY else 'demo leads'} ·
      {'ElevenLabs calling on' if XI_KEY and XI_AGENT and XI_PHONE else 'calling off'}</small><br><br>
      <input name=offer size=40 value="bookkeeping and tax setup for new UK companies" required>
      SIC <input name=sic size=8 placeholder="e.g. 62012">
      Incorporated in last <input name=days size=3 value=60> days
      Max <input name=limit size=3 value=20>
      <button {'disabled' if STATE['running'] else ''}>{'Running…' if STATE['running'] else 'Find & rank customers'}</button>
    </form>"""
    rows = ""
    for l in leads:
        sc = l["score"] or 0
        cls = "hi" if sc >= 70 else "md" if sc >= 45 else "lo"
        link = f"{BASE_URL}/book/{l['token']}"
        rows += f"""<tr><td><span class='s {cls}'>{sc if l['score'] is not None else '…'}</span></td>
          <td><b>{e(l['company'])}</b><br><small>{e(l['contact'] or '')} · {e(l['address'] or '')}<br>
          Inc. {e(l['incorporated'] or '')} · SIC {e(l['sic'] or '')}</small><br><small>{e(l['reason'] or '')}</small></td>
          <td><details><summary>{e(l['subject'] or 'drafting…')}</summary><pre>{e(l['body'] or '')}</pre></details>
          <form method=post action=/send/{l['id']} style=margin-top:6px>
          <input name=to placeholder="their email" size=18 value="{e(l['email'] or '')}">
          <button>Send</button></form><form method=post action=/call/{l['id']} style=margin-top:6px>
          <input name=phone placeholder="+44..." size=14 value="{e(l['phone'] or '')}">
          <button style=background:#f2a65a;color:#111>📞 AI call</button></form>
          <small><a href="{link}" style=color:#8fa6ff>booking page</a></small></td>
          <td>{e(l['status'])}</td></tr>"""
    btab = "".join(f"<tr><td>{dt.datetime.fromisoformat(b['start']):%a %d %b %H:%M}</td>"
                   f"<td>{e(b['company'] or '')}</td><td>{e(b['name'])}</td><td>{e(b['email'])}</td>"
                   f"<td>{e(b['note'] or '')}</td></tr>" for b in booked)
    logs = "<br>".join(e(x) for x in reversed(STATE["log"][-8:]))
    return page("Setter", f"""<h1>Setter</h1><small>Agentic appointment-setting desk</small>{kpi}{form}
      <div class=card><small>Agent log</small><pre>{logs or 'idle'}</pre></div>
      <div class=card><b>Booked meetings</b><table>{btab or '<tr><td class=m>None yet</td></tr>'}</table></div>
      <div class=card><b>Ranked pipeline</b><table><tr><th>Score</th><th>Lead</th><th>Outreach</th><th>Status</th></tr>
      {rows or '<tr><td colspan=4 class=m>Run the agent to find customers</td></tr>'}</table></div>""",
                refresh=STATE["running"])


def booking_page(lead, msg=""):
    e = html.escape
    days = {}
    for s in free_slots():
        days.setdefault(s.strftime("%A %d %B"), []).append(s)
    grid = "".join(f"<p><b>{d}</b><br>" + "".join(
        f"<label class=slot><input type=radio name=start value='{s.isoformat()}' required> {s:%H:%M}</label>"
        for s in ss) + "</p>" for d, ss in days.items())
    return page("Book a call", f"""<h1>Book a call</h1><small>{SLOT_MIN} minutes with {e(SENDER_NAME)}
      · {e(lead['company'])}</small>{f'<div class=card>{msg}</div>' if msg else ''}
      <form class=card method=post><input name=name placeholder="Your name" required>
      <input name=email type=email placeholder="Email" required><br><br>
      <textarea name=note rows=2 cols=50 placeholder="Anything we should know?"></textarea>{grid}
      <button>Confirm booking</button></form>""")


class H(BaseHTTPRequestHandler):
    def send(self, body, ctype="text/html; charset=utf-8", code=200, extra=None):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def form(self):
        n = int(self.headers.get("Content-Length", 0))
        return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}

    def lead_by_token(self):
        tok = self.path.split("/book/")[1].split("/")[0].split("?")[0]
        return q("SELECT * FROM leads WHERE token=?", (tok,), one=True)

    def do_GET(self):
        if self.path == "/":
            return self.send(dashboard())
        if self.path.startswith("/book/") and self.path.endswith("/ics"):
            lead = self.lead_by_token()
            b = lead and q("SELECT * FROM bookings WHERE lead_id=? ORDER BY id DESC", (lead["id"],), one=True)
            if not b:
                return self.send("Not found", code=404)
            return self.send(ics(b["start"], f"Call with {SENDER_NAME}", lead["company"]), "text/calendar",
                             extra={"Content-Disposition": "attachment; filename=meeting.ics"})
        if self.path.startswith("/book/"):
            lead = self.lead_by_token()
            return self.send(booking_page(lead) if lead else page("404", "Link not found"),
                             code=200 if lead else 404)
        if self.path.startswith("/api/slots"):
            return self.send(json.dumps({"slots": [
                {"start": s.isoformat(), "label": s.strftime("%A %d %B at %H:%M")}
                for s in free_slots()[:12]]}), "application/json")
        if self.path == "/api/leads":
            return self.send(json.dumps([dict(r) for r in q("SELECT * FROM leads ORDER BY score DESC")]),
                             "application/json")
        self.send("Not found", code=404)

    def do_POST(self):
        if self.path == "/api/book":   # ElevenLabs webhook tool: {lead_token, start, name, email}
            n = int(self.headers.get("Content-Length", 0))
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                d = {}
            lead = q("SELECT * FROM leads WHERE token=?", (d.get("lead_token", ""),), one=True)
            err = "unknown lead" if not lead else book_slot(
                lead, d.get("start", ""), d.get("name", ""), d.get("email", ""), "Booked on AI call")
            return self.send(json.dumps({"ok": not err, "error": err}), "application/json",
                             code=200 if not err else 409)
        f = self.form()
        if self.path.startswith("/call/"):
            lead = q("SELECT * FROM leads WHERE id=?", (int(self.path.split("/")[2]),), one=True)
            phone = f.get("phone", "").strip().replace(" ", "")
            if lead and phone:
                try:
                    r = place_call(lead, phone)
                    q("UPDATE leads SET phone=?, call_id=?, status='calling' WHERE id=?",
                      (phone, r.get("conversation_id", ""), lead["id"]))
                    log(f"Calling {lead['company']} on {phone}: {r.get('message', '')}")
                except Exception as ex:
                    log(f"Call failed: {ex}")
            return self.redirect("/")
        if self.path == "/run":
            if not STATE["running"]:
                threading.Thread(target=run_agent, daemon=True, args=(
                    f.get("sic", "").strip(), int(f.get("days") or 60),
                    min(int(f.get("limit") or 20), 100), f.get("offer", ""))).start()
                STATE["running"] = True
            return self.redirect("/")
        if self.path.startswith("/send/"):
            lead = q("SELECT * FROM leads WHERE id=?", (int(self.path.split("/")[2]),), one=True)
            to = f.get("to", "").strip()
            if lead and to:
                try:
                    send_email(lead, to)
                    q("UPDATE leads SET status='sent', email=? WHERE id=?", (to, lead["id"]))
                    log(f"Email sent to {to}")
                except Exception as ex:
                    log(f"Send failed: {ex}")
            return self.redirect("/")
        if self.path.startswith("/book/"):
            lead = self.lead_by_token()
            if not lead:
                return self.send("Not found", code=404)
            if book_slot(lead, f.get("start", ""), f.get("name", ""), f.get("email", ""), f.get("note", "")):
                return self.send(booking_page(lead, "That slot was just taken - pick another."))
            when = dt.datetime.fromisoformat(f["start"])
            tok = lead["token"]
            return self.send(page("Booked", f"""<h1>You're booked ✅</h1><div class=card>
              {when:%A %d %B, %H:%M} ({SLOT_MIN} min) with {html.escape(SENDER_NAME)}<br><br>
              <a href="/book/{tok}/ics" style=color:#8fa6ff>Add to calendar (.ics)</a></div>"""))
        self.send("Not found", code=404)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"Setter running on {BASE_URL}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
