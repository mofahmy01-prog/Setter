#!/usr/bin/env python3
"""Setter - an agentic appointment-setting desk.
Alfrd x Cognition "Agents in the Middle" finance track.

PROSPECTOR -> SCORER -> PORTFOLIO ANALYST -> CALLER (voice + email) -> BOOKER -> OUTCOMES
One file, Python standard library only.

Run:      python3 setter.py                 (then open http://localhost:8000)
Demo:     DEMO=1 python3 setter.py
Import:   python3 setter.py import positions.csv [clients.csv] [--dry-run]
"""
import base64, csv, datetime as dt, hashlib, hmac, html, io, json, os, random, re, secrets
import smtplib, sqlite3, sys, threading, time, urllib.error, urllib.parse, urllib.request
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/London")
except Exception:  # no tzdata on this box: fall back to UTC so the demo still runs
    TZ = dt.timezone.utc

ENV = lambda k, d="": os.environ.get(k, d).strip()
PORT = int(ENV("PORT", "8000"))
BASE_URL = ENV("BASE_URL", f"http://localhost:{PORT}").rstrip("/")
DB_PATH = ENV("SETTER_DB", "setter.db")
MODEL = ENV("MODEL", "claude-sonnet-5-5")
SENDER_NAME = ENV("SENDER_NAME", "Mohammed")
DEMO = ENV("DEMO") == "1"
CALL_GAP = int(ENV("CALL_GAP", "30"))      # seconds between bulk calls
CALL_CAP = 10                              # max calls per bulk run
CH = "https://api.company-information.service.gov.uk"

# ---------------------------------------------------------------- storage
LOCK = threading.Lock()
DB = sqlite3.connect(DB_PATH, check_same_thread=False)
DB.row_factory = sqlite3.Row
DB.executescript("""
CREATE TABLE IF NOT EXISTS leads(
  id INTEGER PRIMARY KEY, token TEXT UNIQUE, company_number TEXT UNIQUE,
  company TEXT, director TEXT, first_name TEXT, sic TEXT, incorporated TEXT,
  locality TEXT, score INTEGER, reason TEXT, subject TEXT, body TEXT,
  phone TEXT, email TEXT, status TEXT DEFAULT 'new', conversation_id TEXT,
  offer TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS bookings(
  id INTEGER PRIMARY KEY, lead_token TEXT, start TEXT UNIQUE,
  name TEXT, email TEXT, created_at TEXT);
""")
for col in ("portfolio TEXT", "analysis TEXT", "talking_point TEXT", "transcript TEXT",
            "outcome TEXT", "outcome_note TEXT"):
    try:  # migrate databases created by the previous version
        DB.execute(f"ALTER TABLE leads ADD COLUMN {col}")
    except sqlite3.OperationalError:
        pass
DB.commit()


def q(sql, args=(), one=False):
    with LOCK:
        cur = DB.execute(sql, args)
        DB.commit()
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


STATE = {"running": False, "calling_all": False, "log": []}


def log(msg):
    line = f"{dt.datetime.now().strftime('%H:%M:%S')}  {msg}"
    print("[agent]", line, flush=True)
    STATE["log"].append(line)
    STATE["log"] = STATE["log"][-120:]


def http_json(url, method="GET", data=None, headers=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def claude(prompt, max_tokens=4000, timeout=120):
    """One Messages API call over raw HTTP. Raises if unavailable, so callers fall back."""
    key = ENV("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("no ANTHROPIC_API_KEY")
    resp = http_json("https://api.anthropic.com/v1/messages", "POST",
                     {"model": MODEL, "max_tokens": max_tokens, "output_config": {"effort": "low"},
                      "messages": [{"role": "user", "content": prompt}]},
                     {"x-api-key": key, "anthropic-version": "2023-06-01"}, timeout=timeout)
    if resp.get("stop_reason") == "refusal":
        raise RuntimeError("model declined the request")
    return "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")


def claude_json(prompt, max_tokens=4000):
    m = re.search(r"\{.*\}", claude(prompt, max_tokens), re.S)
    return json.loads(m.group(0)) if m else {}


# ---------------------------------------------------------------- 1. PROSPECTOR
DEMO_LEADS = [
    ("15912345", "Northbank Ledger Ltd", "Sarah Okafor", "69201", 9, "London"),
    ("15923456", "Brightwater Bookkeeping Ltd", "James Whitfield", "69202", 21, "Manchester"),
    ("15934567", "Kestrel Payroll Services Ltd", "Priya Raman", "69203", 4, "Leeds"),
    ("15945678", "Thistle & Oak Accountancy Ltd", "Callum Fraser", "69201", 38, "Edinburgh"),
    ("15956789", "Harbourline Tax Advisors Ltd", "Emily Hughes", "69203", 13, "Bristol"),
    ("15967890", "Copperleaf Finance Partners Ltd", "Daniel Mensah", "64999", 55, "Birmingham"),
    ("15978901", "Meridian Audit Co Ltd", "Olivia Clarke", "69201", 72, "Cambridge"),
    ("15989012", "Lanternfish Fintech Ltd", "Tom Ashby", "62012", 2, "Brighton"),
]
DEMO_NUMBERS = {num: f"+4477009001{i:02d}" for i, (num, *_r) in enumerate(DEMO_LEADS)}  # Ofcom drama range


def first_name(director):
    if "," in director:  # Companies House gives "SURNAME, Firstname Middle"
        director = director.split(",", 1)[1]
    parts = director.strip().split()
    return parts[0].title() if parts else "there"


def nice_name(director):
    if "," in director:
        sur, rest = director.split(",", 1)
        director = f"{rest.strip()} {sur.strip()}"
    return director.title()


def ch_get(path, key):
    auth = base64.b64encode(f"{key}:".encode()).decode()
    return http_json(CH + path, headers={"Authorization": f"Basic {auth}"}, timeout=20)


def prospect(sic, days, maxn):
    key = ENV("CH_API_KEY")
    if key:
        try:
            since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
            params = urllib.parse.urlencode({"sic_codes": sic, "incorporated_from": since,
                                             "company_status": "active", "size": maxn})
            log(f"PROSPECTOR: Companies House search SIC {sic}, since {since}")
            items = ch_get(f"/advanced-search/companies?{params}", key).get("items", [])[:maxn]
            n = 0
            for it in items:
                num, director = it.get("company_number"), "Director"
                try:
                    offs = ch_get(f"/company/{num}/officers", key).get("items", [])
                    act = [o for o in offs if o.get("officer_role") == "director" and not o.get("resigned_on")]
                    if act:
                        director = act[0].get("name", director)
                except Exception as e:
                    log(f"PROSPECTOR: officers lookup failed for {num} ({e})")
                n += 1
                yield dict(company_number=num, company=it.get("company_name", "?").title(),
                           director=nice_name(director), first_name=first_name(director),
                           sic=",".join(it.get("sic_codes") or [sic]), incorporated=it.get("date_of_creation", ""),
                           locality=(it.get("registered_office_address") or {}).get("locality", ""))
            if n:
                return
            log("PROSPECTOR: no live results, using demo leads")
        except Exception as e:
            log(f"PROSPECTOR: Companies House unavailable ({e}), using demo leads")
    else:
        log("PROSPECTOR: no CH_API_KEY, using demo leads")
    for num, co, d, s, age, loc in DEMO_LEADS[:maxn]:
        yield dict(company_number=num, company=co, director=d, first_name=d.split()[0], sic=s,
                   incorporated=(dt.date.today() - dt.timedelta(days=age)).isoformat(), locality=loc)


# ---------------------------------------------------------------- 2. SCORER
def age_days(lead):
    try:
        return (dt.date.today() - dt.date.fromisoformat(lead["incorporated"])).days
    except Exception:
        return None


def heuristic(lead, offer):
    a = age_days(lead)
    if a is None:  # imported client (no incorporation date): score on portfolio flags
        an = json.loads(lead["analysis"]) if lead.get("analysis") else None
        nflags = len(an["flags"]) if an else 0
        score = min(95, 45 + 12 * nflags)
        reason = f"{nflags} portfolio flag(s) worth a review conversation." if an else "Existing client, no portfolio yet."
    else:
        score = max(15, min(95, 95 - a))  # newer company = hotter: setting up finance now
        reason = f"Incorporated {a} days ago - likely organising finances right now."
    subj = f"{lead['company']}: a quick portfolio review?"
    body = (f"Hi {lead['first_name']},\n\n{offer}\n\nWorth a 30-minute review? "
            f"Pick any time here: {{booking_link}}\n\nBest,\n{SENDER_NAME}")
    return dict(score=score, reason=reason, subject=subj, body=body)


def claude_score(batch, offer):
    """Score up to 10 leads with one Claude call. Returns {company_number: dict}."""
    rows = [{k: l[k] for k in ("company_number", "company", "director", "sic", "incorporated", "locality")}
            | {"age_days": age_days(l)} for l in batch]
    return claude_json(
        "You are a B2B sales analyst. Our offer:\n" + offer + "\n\nLeads (UK):\n" + json.dumps(rows, indent=1)
        + "\n\nFor EVERY lead return a JSON object keyed by company_number with fields: "
          "score (0-100 fit for the offer), reason (one line, under 20 words), "
          "subject (email subject), body (short friendly cold email to the person by first name, "
          f"under 90 words, signed {SENDER_NAME}, ending with the literal placeholder {{booking_link}}). "
          "Never give investment advice. Reply with only the JSON object, no prose, no code fences.", 8000)


def score_all(offer):
    leads = [dict(r) for r in q("SELECT * FROM leads WHERE score IS NULL")]
    for i in range(0, len(leads), 10):
        batch, res = leads[i:i + 10], {}
        try:
            log(f"SCORER: sending {len(batch)} leads to Claude ({MODEL})" if ENV("ANTHROPIC_API_KEY")
                else f"SCORER: no ANTHROPIC_API_KEY, heuristic scoring {len(batch)} leads")
            if ENV("ANTHROPIC_API_KEY"):
                res = claude_score(batch, offer)
        except Exception as e:
            log(f"SCORER: Claude unavailable ({e}), heuristic fallback")
        for l in batch:
            r = res.get(l["company_number"]) or heuristic(l, offer)
            try:
                s = max(0, min(100, int(r.get("score", 50))))
            except Exception:
                s = 50
            q("UPDATE leads SET score=?, reason=?, subject=?, body=?, status=CASE WHEN status='new' "
              "THEN 'ranked' ELSE status END WHERE id=?",
              (s, str(r.get("reason", ""))[:200], str(r.get("subject", "")), str(r.get("body", "")), l["id"]))
            log(f"SCORER: {l['company']} -> {s}")


# ---------------------------------------------------------------- 3. PORTFOLIO ANALYST
CASH_TICKERS = {"CASH", "GBP", "USD", "EUR", "CASHGBP", "MMF"}


def num(v):
    s = str(v if v is not None else "").strip().replace(",", "").replace("£", "").replace("$", "").replace("%", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").strip()
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


def norm(h):
    return re.sub(r"[^a-z0-9]+", "_", str(h).strip().lower()).strip("_")


# Column aliases for Alfrd's (or any) client/positions export -> our format
ALIASES = {
    "client_id": ["client_id", "clientid", "client_ref", "client_code", "account_id", "account_number", "account",
                  "customer_id", "portfolio_id", "household_id", "investor_id", "client"],
    "client_name": ["client_name", "full_name", "name", "customer_name", "account_name", "investor_name",
                    "account_holder", "holder_name"],
    "first": ["first_name", "firstname", "forename", "given_name"],
    "last": ["last_name", "lastname", "surname", "family_name"],
    "company": ["company", "employer", "business", "company_name", "organisation", "organization"],
    "phone": ["phone", "mobile", "telephone", "phone_number", "mobile_number", "tel"],
    "email": ["email", "email_address", "e_mail"],
    "ticker": ["ticker", "symbol", "ticker_symbol", "epic", "instrument", "security", "isin", "sedol",
               "asset", "holding", "security_name", "instrument_name", "asset_name", "fund", "stock"],
    "qty": ["qty", "quantity", "units", "shares", "holding_units", "nominal", "position", "no_of_units", "amount_held"],
    "price": ["price", "last_price", "market_price", "current_price", "close", "close_price", "price_gbp",
              "unit_price", "latest_price", "mid_price"],
    "value": ["market_value", "value", "mv", "current_value", "valuation", "value_gbp", "market_value_gbp",
              "holding_value", "position_value", "total_value"],
    "cost": ["cost", "avg_cost", "average_cost", "unit_cost", "cost_price", "purchase_price", "book_price",
             "avg_price", "average_price", "cost_per_unit", "acquisition_price"],
    "total_cost": ["book_cost", "cost_basis", "total_cost", "book_value", "acquisition_cost", "amount_invested",
                   "invested", "book_cost_gbp"],
    "sector": ["sector", "industry", "gics_sector", "asset_class", "category", "asset_type", "sector_name"],
}


def detect(headers):
    """Map our field -> the file's header. First alias that matches wins."""
    nh = {norm(h): h for h in headers}
    return {f: next((nh[a] for a in al if a in nh), None) for f, al in ALIASES.items()}


def row_to_position(r, m):
    g = lambda f: r.get(m[f]) if m.get(f) else None
    ticker = str(g("ticker") or "").strip().upper()
    if not ticker:
        return None
    qty, price, value = num(g("qty")), num(g("price")), num(g("value"))
    cost, tcost = num(g("cost")), num(g("total_cost"))
    sector = str(g("sector") or "").strip() or ("Cash" if ticker in CASH_TICKERS else "Unknown")
    if ticker in CASH_TICKERS or sector.lower() == "cash":
        amt = value if value is not None else (qty or 0) * (price or 1)
        return dict(ticker="CASH", qty=round(amt, 2), price=1.0, cost=1.0, sector="Cash")
    if qty is None and value is not None and price:
        qty = value / price
    if price is None and value is not None and qty:
        price = value / qty
    if qty is None and value is not None:
        qty, price = 1.0, value
    if qty is None or price is None:
        return None
    if cost is None and tcost is not None and qty:
        cost = tcost / qty
    if cost is None:
        cost = price
    return dict(ticker=ticker, qty=qty, price=price, cost=cost, sector=sector)


def parse_portfolio(text):
    """Accept our CSV (ticker,qty,price,cost,sector) or any aliased export."""
    rd = csv.DictReader(io.StringIO(text.strip()))
    m = detect(rd.fieldnames or [])
    out = [p for p in (row_to_position(r, m) for r in rd) if p]
    return out


def to_csv(positions):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ticker", "qty", "price", "cost", "sector"])
    for p in positions:
        w.writerow([p["ticker"], round(p["qty"], 4), round(p["price"], 4), round(p["cost"], 4), p["sector"]])
    return buf.getvalue()


def gbp(x):
    a = abs(x)
    s = f"£{a/1e6:.2f}m" if a >= 1e6 else f"£{a/1e3:.0f}k" if a >= 1e4 else f"£{a:,.0f}"
    return ("-" if x < 0 else "") + s


def analyse_portfolio(positions):
    rows = []
    for p in positions:
        v = p["qty"] * p["price"]
        g = 0.0 if p["sector"] == "Cash" else p["qty"] * (p["price"] - p["cost"])
        basis = p["qty"] * p["cost"]
        rows.append(dict(p, value=v, gain=g, gain_pct=(g / basis * 100) if basis and p["sector"] != "Cash" else 0.0))
    total = sum(r["value"] for r in rows) or 0.0
    if total <= 0:
        return {"total": 0, "positions": [], "flags": [], "summary": "Empty portfolio", "key_risk": "",
                "all_flags": "", "hhi": 0, "effective_n": 0, "sectors": {}, "cash_pct": 0, "top": None}
    for r in rows:
        r["weight"] = r["value"] / total * 100
    cash = sum(r["value"] for r in rows if r["sector"] == "Cash")
    cash_pct = cash / total * 100
    sectors = {}
    for r in rows:
        sectors[r["sector"]] = sectors.get(r["sector"], 0) + r["weight"]
    invested = [r for r in rows if r["sector"] != "Cash"]
    top = max(invested, key=lambda r: r["value"]) if invested else None
    hhi = sum((r["weight"] / 100) ** 2 for r in rows) * 10000
    eff_n = 10000 / hhi if hhi else 0
    flags = []
    for r in sorted(invested, key=lambda r: -r["weight"]):
        if r["weight"] > 25:
            flags.append(dict(code="concentration", ticker=r["ticker"], pct=round(r["weight"]), sev=r["weight"] / 25,
                              text=f"{r['ticker']} is {r['weight']:.0f}% of the portfolio (single stock >25%)"))
    for s, w in sorted(sectors.items(), key=lambda kv: -kv[1]):
        if s != "Cash" and w > 50:
            flags.append(dict(code="sector", sector=s, pct=round(w), sev=w / 50, text=f"{s} is {w:.0f}% of the portfolio (sector >50%)"))
    big_gains = [r for r in invested if r["gain"] > 50000]
    if big_gains:
        tg = sum(r["gain"] for r in big_gains)
        names = ", ".join(r["ticker"] for r in sorted(big_gains, key=lambda r: -r["gain"])[:3])
        flags.append(dict(code="gains", amount=round(tg), tickers=names, sev=tg / 50000,
                          text=f"Unrealised gains of {gbp(tg)} in {names} (>£50k: CGT and ISA/pension planning)"))
    losers = [r for r in invested if r["gain"] < 0]
    if losers:
        tl = sum(r["gain"] for r in losers)
        names = ", ".join(r["ticker"] for r in sorted(losers, key=lambda r: r["gain"])[:3])
        flags.append(dict(code="losses", amount=round(tl), tickers=names, count=len(losers),
                          sev=1.0 + min(0.5, abs(tl) / max(total, 1) * 5),
                          text=f"{len(losers)} position(s) below cost, {gbp(tl)} in total ({names}): possible tax-loss harvesting"))
    if cash_pct > 20:
        flags.append(dict(code="cash", pct=round(cash_pct), amount=round(cash), sev=cash_pct / 20,
                          text=f"Cash is {cash_pct:.0f}% ({gbp(cash)}) of the portfolio (>20%)"))
    flags.sort(key=lambda f: -f["sev"])  # top flag = furthest past its threshold
    for f in flags:
        f["sev"] = round(f["sev"], 2)
    top_sector = max(((s, w) for s, w in sectors.items() if s != "Cash"), key=lambda kv: kv[1], default=("-", 0))
    summary = (f"{gbp(total)} across {len(invested)} holdings; "
               + (f"top holding {top['ticker']} {top['weight']:.0f}%; " if top else "")
               + f"cash {cash_pct:.0f}%; largest sector {top_sector[0]} {top_sector[1]:.0f}%; "
               + f"HHI {hhi:.0f} (~{eff_n:.1f} effective positions); "
               + f"unrealised P/L {gbp(sum(r['gain'] for r in invested))}")
    return {"total": round(total, 2), "cash_pct": round(cash_pct, 1),
            "top": {"ticker": top["ticker"], "pct": round(top["weight"], 1)} if top else None,
            "sectors": {s: round(w, 1) for s, w in sorted(sectors.items(), key=lambda kv: -kv[1])},
            "hhi": round(hhi), "effective_n": round(eff_n, 1),
            "positions": [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()} for r in rows],
            "flags": flags, "summary": summary,
            "key_risk": flags[0]["text"] if flags else "No major flags",
            "all_flags": "; ".join(f["text"] for f in flags) or "none"}


BANNED = re.compile(r"\b(buy|buys|buying|bought|sell|sells|selling|sold|should|recommend\w*|advis\w*)\b", re.I)


def template_opener(first, f):
    if not f:
        return f"{first}, your portfolio looks fairly balanced at first glance - {SENDER_NAME} likes to check in on how it's tracking against your plans."
    c = f["code"]
    if c == "concentration":
        return f"{first}, I noticed {f['ticker']} makes up about {f['pct']}% of your portfolio - that's a big share riding on one company."
    if c == "sector":
        return f"{first}, around {f['pct']}% of your portfolio sits in {f['sector']} - quite a lot of eggs in one basket."
    if c == "gains":
        return f"{first}, it looks like you're sitting on about {gbp(f['amount'])} of unrealised gains - nice position to be in, and it has tax angles worth understanding."
    if c == "losses":
        return f"{first}, a few holdings like {f['tickers'].split(',')[0]} are below what you paid - those can matter at tax time."
    if c == "cash":
        return f"{first}, I noticed about {f['pct']}% of your portfolio is in cash - roughly {gbp(f['amount'])} sitting uninvested."
    return f"{first}, {f['text']}."


def write_opener(lead, an):
    f = an["flags"][0] if an["flags"] else None
    fallback = template_opener(lead["first_name"], f)
    if not ENV("ANTHROPIC_API_KEY"):
        return fallback
    try:
        text = claude(
            f"Write ONE spoken opening line for a phone call to {lead['first_name']}, on behalf of {SENDER_NAME}.\n"
            f"Portfolio summary: {an['summary']}\nTop flag: {f['text'] if f else 'none'}\n\n"
            "Rules: 35 words max. A neutral observation about the top flag, never advice, never a recommendation. "
            "Never use the words buy, sell, should, recommend or advise. Conversational UK English. "
            "Output only the line, no quotes.", 300).strip().strip('"')
        if not text or BANNED.search(text) or len(text.split()) > 35:
            log(f"ANALYST: opener for {lead['company']} broke the rules, using template")
            return fallback
        return text
    except Exception as e:
        log(f"ANALYST: Claude unavailable for opener ({e}), using template")
        return fallback


def analyse_lead(lead_id):
    lead = dict(q("SELECT * FROM leads WHERE id=?", (lead_id,), one=True))
    positions = parse_portfolio(lead["portfolio"] or "")
    if not positions:
        log(f"ANALYST: {lead['company']} has no readable positions")
        return None
    an = analyse_portfolio(positions)
    an["talking_point"] = write_opener(lead, an)
    q("UPDATE leads SET portfolio=?, analysis=?, talking_point=? WHERE id=?",
      (to_csv(positions), json.dumps(an), an["talking_point"], lead_id))
    log(f"ANALYST: {lead['company']} {gbp(an['total'])}, {len(an['flags'])} flag(s) - {an['key_risk']}")
    return an


def analysis_payload(lead):
    an = json.loads(lead["analysis"]) if lead["analysis"] else None
    if not an:
        return {"lead_token": lead["token"], "analysed": False, "portfolio_summary": "No portfolio on file",
                "key_risk": "", "talking_point": "", "all_flags": ""}
    return {"lead_token": lead["token"], "analysed": True, "first_name": lead["first_name"], "company": lead["company"],
            "portfolio_summary": an["summary"], "key_risk": an["key_risk"],
            "talking_point": lead["talking_point"] or "", "all_flags": an["all_flags"],
            "flags": an["flags"], "total": an["total"], "cash_pct": an["cash_pct"], "top_holding": an["top"],
            "sectors": an["sectors"], "hhi": an["hhi"], "effective_n": an["effective_n"],
            "positions": an["positions"]}


def sample_portfolio(seed):
    """Deterministic demo portfolios, each built to trip a different flag."""
    rnd = random.Random(seed)
    k = rnd.uniform(0.6, 1.6)
    t = [
        [("NVDA", 1400, 118, 32, "Technology"), ("MSFT", 300, 410, 300, "Technology"), ("AAPL", 400, 225, 160, "Technology"),
         ("ULVR", 900, 46, 41, "Consumer Staples"), ("VWRL", 600, 112, 95, "Global Equity"), ("CASH", 25000, 1, 1, "Cash")],
        [("CASH", 180000, 1, 1, "Cash"), ("VWRL", 600, 112, 104, "Global Equity"), ("HSBA", 6000, 7.1, 6.2, "Financials"),
         ("AZN", 300, 118, 125, "Healthcare"), ("BP.", 8000, 3.9, 4.6, "Energy")],
        [("TSLA", 200, 340, 410, "Consumer Discretionary"), ("BARC", 20000, 2.6, 2.9, "Financials"), ("RIO", 900, 48, 61, "Materials"),
         ("SHEL", 2000, 26, 24, "Energy"), ("VUSA", 800, 92, 70, "Global Equity"), ("GSK", 1500, 14.5, 16.8, "Healthcare"),
         ("CASH", 12000, 1, 1, "Cash")],
        [("LLOY", 90000, 0.55, 0.42, "Financials"), ("HSBA", 9000, 7.1, 5.0, "Financials"), ("BARC", 25000, 2.6, 1.6, "Financials"),
         ("LSEG", 300, 108, 80, "Financials"), ("ISF", 4000, 8.3, 7.4, "UK Equity"), ("CASH", 15000, 1, 1, "Cash")],
    ][seed % 4]
    rows = [dict(ticker=a, qty=(round(b * k) if a != "CASH" else round(b * k, 2)), price=c, cost=d, sector=e)
            for a, b, c, d, e in t]
    return to_csv(rows)


# ---------------------------------------------------------------- Alfrd importer
def read_table(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        text = f.read()
    if path.lower().endswith(".json"):
        data = json.loads(text)
        return data if isinstance(data, list) else next(v for v in data.values() if isinstance(v, list))
    dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|") if text else csv.excel
    return list(csv.DictReader(io.StringIO(text), dialect=dialect))


def import_alfrd(positions_rows, client_rows=None, dry_run=False, offer=""):
    """Map Alfrd client/positions columns to ticker,qty,price,cost,sector and upsert one lead per client."""
    pm = detect(positions_rows[0].keys()) if positions_rows else {}
    cm = detect(client_rows[0].keys()) if client_rows else {}
    report = {"positions_mapping": {k: v for k, v in pm.items() if v},
              "clients_mapping": {k: v for k, v in cm.items() if v}, "clients": 0, "positions": 0, "skipped_rows": 0}
    clients = {}
    for r in client_rows or []:
        cid = str(r.get(cm["client_id"]) or "").strip() if cm.get("client_id") else ""
        if cid:
            clients[cid] = r
    by_client = {}
    for r in positions_rows:
        cid = str(r.get(pm["client_id"]) or "").strip() if pm.get("client_id") else "default"
        p = row_to_position(r, pm)
        if not p:
            report["skipped_rows"] += 1
            continue
        by_client.setdefault(cid or "default", {"rows": [], "src": r})["rows"].append(p)
    for cid, d in by_client.items():
        src = {**d["src"], **clients.get(cid, {})}
        m = {**pm, **{k: v for k, v in cm.items() if v}}
        g = lambda f: str(src.get(m[f]) or "").strip() if m.get(f) else ""
        name = g("client_name") or " ".join(x for x in (g("first"), g("last")) if x) or f"Client {cid}"
        merged = {}
        for p in d["rows"]:  # merge duplicate tickers
            if p["ticker"] in merged:
                a = merged[p["ticker"]]
                tq = a["qty"] + p["qty"]
                a["cost"] = (a["cost"] * a["qty"] + p["cost"] * p["qty"]) / tq if tq else a["cost"]
                a["qty"] = tq
            else:
                merged[p["ticker"]] = dict(p)
        report["clients"] += 1
        report["positions"] += len(merged)
        if dry_run:
            continue
        tok = secrets.token_urlsafe(8)
        q("INSERT OR IGNORE INTO leads(token, company_number, company, director, first_name, sic, incorporated,"
          " locality, offer, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
          (tok, f"ALFRD-{cid}", g("company") or name, name, first_name(name), "client", "", "", offer,
           dt.datetime.now().isoformat()))
        q("UPDATE leads SET portfolio=?, analysis=NULL, score=NULL, phone=COALESCE(NULLIF(?, ''), phone),"
          " email=COALESCE(NULLIF(?, ''), email) WHERE company_number=?",
          (to_csv(merged.values()), g("phone"), g("email"), f"ALFRD-{cid}"))
    return report


# ---------------------------------------------------------------- pipeline
def analyse_pending():
    for r in q("SELECT id FROM leads WHERE portfolio IS NOT NULL AND analysis IS NULL ORDER BY score DESC"):
        analyse_lead(r["id"])


def run_agent(offer, sic, days, maxn):
    STATE["running"] = True
    try:
        log(f"AGENT: start - offer='{offer[:60]}', SIC {sic}, last {days}d, max {maxn}")
        n = 0
        for lead in prospect(sic, days, maxn):
            q("INSERT OR IGNORE INTO leads(token, company_number, company, director, first_name, sic,"
              " incorporated, locality, offer, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (secrets.token_urlsafe(8), lead["company_number"], lead["company"], lead["director"],
               lead["first_name"], lead["sic"], lead["incorporated"], lead["locality"], offer,
               dt.datetime.now().isoformat()))
            q("UPDATE leads SET offer=? WHERE company_number=?", (offer, lead["company_number"]))
            if lead["company_number"] in DEMO_NUMBERS:  # demo leads get a sample portfolio + fictional number
                idx = list(DEMO_NUMBERS).index(lead["company_number"])
                q("UPDATE leads SET portfolio=COALESCE(portfolio, ?), phone=COALESCE(phone, ?) WHERE company_number=?",
                  (sample_portfolio(idx), DEMO_NUMBERS[lead["company_number"]], lead["company_number"]))
            n += 1
            log(f"PROSPECTOR: found {lead['company']} (director {lead['director']})")
            if DEMO:
                time.sleep(0.7)
        log(f"PROSPECTOR: {n} leads")
        score_all(offer)
        analyse_pending()
        log("AGENT: done - pipeline ranked and analysed.")
        if DEMO:
            threading.Thread(target=demo_autobook, daemon=True).start()
    except Exception as e:
        log(f"AGENT: error {e}")
    finally:
        STATE["running"] = False


def demo_autobook():
    """DEMO: the top hot lead gets an AI call and books itself 5s later."""
    lead = q("SELECT * FROM leads WHERE score>=70 AND analysis IS NOT NULL AND status NOT IN ('booked') "
             "ORDER BY score DESC LIMIT 1", one=True)
    if not lead:
        return
    conv = ai_call(lead, lead["phone"] or "+447700900999")
    log(f"DEMO: {lead['company']} on the phone, auto-booking in 5s")
    time.sleep(5)
    slots = free_slots()
    if not slots:
        return
    code, res = book(lead["token"], slots[0]["start"], lead["director"], lead["email"] or "")
    tp = lead["talking_point"] or ""
    handle_call_result({"type": "post_call_transcription", "data": {
        "conversation_id": conv,
        "transcript": [
            {"role": "agent", "message": f"Hi, it's Alex calling for {SENDER_NAME}. {tp}"},
            {"role": "user", "message": "Ha, yes, I've been meaning to look at that."},
            {"role": "agent", "message": f"{SENDER_NAME} does 30-minute portfolio reviews. I have {slots[0]['label']} free."},
            {"role": "user", "message": "That works, book me in."},
            {"role": "agent", "message": res.get("confirmation", "You're booked.")}],
        "analysis": {"call_successful": "success", "transcript_summary": "Prospect agreed to a 30-min portfolio review."}}})


# ---------------------------------------------------------------- 4. CALLER
def booking_link(lead):
    return f"{BASE_URL}/book/{lead['token']}"


def ai_call(lead, to_number):
    key, agent, phone_id = ENV("ELEVENLABS_API_KEY"), ENV("ELEVENLABS_AGENT_ID"), ENV("ELEVENLABS_PHONE_ID")
    ap = analysis_payload(lead)
    dyn = {"first_name": lead["first_name"], "company": lead["company"], "offer": lead["offer"] or "",
           "reason": lead["reason"] or "", "lead_token": lead["token"], "booking_link": booking_link(lead),
           "portfolio_summary": ap["portfolio_summary"], "key_risk": ap["key_risk"],
           "talking_point": ap["talking_point"] or f"I'm calling on behalf of {SENDER_NAME}.",
           "all_flags": ap["all_flags"]}
    payload = {"agent_id": agent, "agent_phone_number_id": phone_id, "to_number": to_number,
               "conversation_initiation_client_data": {"dynamic_variables": dyn}}
    conv = None
    if key and agent and phone_id:
        try:
            r = http_json("https://api.elevenlabs.io/v1/convai/twilio/outbound-call", "POST", payload,
                          {"xi-api-key": key}, timeout=30)
            conv = r.get("conversation_id") or r.get("callSid")
            log(f"CALLER: ElevenLabs dialling {to_number} for {lead['company']} (conv {conv})")
        except Exception as e:
            log(f"CALLER: ElevenLabs failed ({e}), simulating call")
    else:
        log(f"CALLER: ElevenLabs not configured, simulating call to {lead['company']}")
    conv = conv or f"sim_{secrets.token_hex(4)}"
    q("UPDATE leads SET phone=?, conversation_id=?, status=CASE WHEN status='booked' THEN status ELSE 'calling' END"
      " WHERE id=?", (to_number, conv, lead["id"]))
    return conv


def call_all_hot():
    STATE["calling_all"] = True
    try:
        leads = q("SELECT * FROM leads WHERE score>=70 AND analysis IS NOT NULL AND status NOT IN ('booked','calling')"
                  " ORDER BY score DESC")
        todo = [l for l in leads if l["phone"]][:CALL_CAP]
        skipped = len([l for l in leads if not l["phone"]])
        log(f"CALLER: bulk run - {len(todo)} call(s), {CALL_GAP}s apart" + (f", {skipped} skipped (no phone)" if skipped else ""))
        for i, l in enumerate(todo):
            if i:
                time.sleep(CALL_GAP)
            ai_call(l, l["phone"])
        log("CALLER: bulk run finished")
    except Exception as e:
        log(f"CALLER: bulk run error {e}")
    finally:
        STATE["calling_all"] = False


def send_email(lead, to):
    user, pw = ENV("SMTP_USER"), ENV("SMTP_PASS")
    body = (lead["body"] or "").replace("{booking_link}", booking_link(lead))
    if booking_link(lead) not in body:
        body += f"\n\nBook a time: {booking_link(lead)}"
    sent = False
    if user and pw:
        try:
            msg = EmailMessage()
            msg["From"], msg["To"], msg["Subject"] = f"{SENDER_NAME} <{user}>", to, lead["subject"] or "Quick question"
            msg.set_content(body)
            host, port = ENV("SMTP_HOST", "smtp.gmail.com"), int(ENV("SMTP_PORT", "465"))
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=20) as s:
                    s.login(user, pw)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=20) as s:
                    s.starttls()
                    s.login(user, pw)
                    s.send_message(msg)
            sent = True
            log(f"CALLER: emailed {to} ({lead['company']})")
        except Exception as e:
            log(f"CALLER: SMTP failed ({e}), email marked as drafted")
    else:
        log(f"CALLER: no SMTP creds, email to {to} simulated")
    q("UPDATE leads SET email=?, status=CASE WHEN status IN ('calling','booked') THEN status ELSE 'emailed' END"
      " WHERE id=?", (to, lead["id"]))
    return sent


# ---------------------------------------------------------------- 5. BOOKER
def free_slots(days=7):
    taken = {r["start"] for r in q("SELECT start FROM bookings")}
    now = dt.datetime.now(TZ)
    out = []
    for d in range(0, days + 1):
        day = (now + dt.timedelta(days=d)).date()
        if day.weekday() >= 5:
            continue
        for mins in range(9 * 60, 17 * 60, 30):
            s = dt.datetime(day.year, day.month, day.day, mins // 60, mins % 60, tzinfo=TZ)
            if s <= now + dt.timedelta(minutes=30) or s > now + dt.timedelta(days=days):
                continue
            if s.isoformat() not in taken:
                out.append({"start": s.isoformat(), "label": s.strftime("%a %d %b, %H:%M")})
    return out


def book(token, start, name, email):
    lead = q("SELECT * FROM leads WHERE token=?", (token,), one=True)
    if not lead:
        return 404, {"ok": False, "error": "unknown lead_token"}
    try:
        s = dt.datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        s = (s.replace(tzinfo=TZ) if s.tzinfo is None else s).astimezone(TZ)
    except Exception:
        return 400, {"ok": False, "error": "start must be ISO 8601"}
    iso = s.isoformat()
    if iso not in {x["start"] for x in free_slots()}:
        return 409, {"ok": False, "error": "slot not available", "slots": free_slots()[:6]}
    try:
        q("INSERT INTO bookings(lead_token, start, name, email, created_at) VALUES(?,?,?,?,?)",
          (token, iso, name or lead["director"], email or lead["email"] or "", dt.datetime.now().isoformat()))
    except sqlite3.IntegrityError:  # bookings.start is UNIQUE: no double-booking, even under races
        return 409, {"ok": False, "error": "slot just taken", "slots": free_slots()[:6]}
    b = q("SELECT id FROM bookings WHERE start=?", (iso,), one=True)
    q("UPDATE leads SET status='booked', outcome='booked', email=COALESCE(NULLIF(?, ''), email) WHERE token=?",
      (email or "", token))
    label = s.strftime("%A %d %B at %H:%M")
    log(f"BOOKER: {lead['company']} booked for {label} UK time")
    return 200, {"ok": True, "booking_id": b["id"], "start": iso, "label": label,
                 "confirmation": f"You're booked for a 30-minute portfolio review with {SENDER_NAME} on {label} UK time.",
                 "ics": f"{BASE_URL}/ics/{b['id']}"}


def ics(bid):
    b = q("SELECT b.*, l.company FROM bookings b JOIN leads l ON l.token=b.lead_token WHERE b.id=?", (bid,), one=True)
    if not b:
        return None
    s = dt.datetime.fromisoformat(b["start"]).astimezone(dt.timezone.utc)
    f = lambda t: t.strftime("%Y%m%dT%H%M%SZ")
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Setter//EN", "BEGIN:VEVENT",
        f"UID:setter-{b['id']}@setter", f"DTSTAMP:{f(dt.datetime.now(dt.timezone.utc))}",
        f"DTSTART:{f(s)}", f"DTEND:{f(s + dt.timedelta(minutes=30))}",
        f"SUMMARY:Portfolio review with {SENDER_NAME} - {b['company']}", "END:VEVENT", "END:VCALENDAR", ""])


# ---------------------------------------------------------------- 6. CALL OUTCOMES
OUTCOMES = ("booked", "interested", "callback", "not interested")


def transcript_text(t):
    if isinstance(t, str):
        return t
    lines = []
    for turn in t or []:
        if isinstance(turn, dict) and turn.get("message"):
            who = "Agent" if turn.get("role") == "agent" else "Prospect"
            lines.append(f"{who}: {turn['message']}")
    return "\n".join(lines)


def classify_outcome(text, booked):
    if booked:
        return "booked", "Meeting in the calendar."
    if ENV("ANTHROPIC_API_KEY") and text:
        try:
            r = claude_json("Classify this sales call transcript. Reply with only JSON "
                            '{"outcome": one of "booked","interested","callback","not interested", '
                            '"note": "one line, under 15 words"}.\n\n' + text[:12000], 300)
            if r.get("outcome") in OUTCOMES:
                return r["outcome"], str(r.get("note", ""))[:160]
        except Exception as e:
            log(f"OUTCOMES: Claude unavailable ({e}), keyword fallback")
    t = text.lower()
    if re.search(r"not interested|no thanks|no thank you|remove me|don't call|stop calling", t):
        return "not interested", "Declined."
    if re.search(r"call (me )?back|callback|another time|next week|later|busy", t):
        return "callback", "Asked to be called back."
    if re.search(r"interested|sounds good|send (me )?(some|more|the)|tell me more|email me", t):
        return "interested", "Showed interest, no time agreed."
    return "callback", "No clear outcome - follow up."


def verify_signature(raw, header):
    secret = ENV("ELEVENLABS_WEBHOOK_SECRET")
    if not secret:
        return True
    try:
        parts = dict(p.split("=", 1) for p in (header or "").split(","))
        mac = hmac.new(secret.encode(), f"{parts['t']}.{raw}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(mac, parts.get("v0", "")) and abs(time.time() - int(parts["t"])) < 1800
    except Exception:
        return False


def handle_call_result(payload):
    d = payload.get("data", payload) if isinstance(payload, dict) else {}
    conv = d.get("conversation_id")
    dyn = ((d.get("conversation_initiation_client_data") or {}).get("dynamic_variables") or {})
    lead = (q("SELECT * FROM leads WHERE conversation_id=?", (conv,), one=True) if conv else None) or \
           (q("SELECT * FROM leads WHERE token=?", (dyn.get("lead_token") or d.get("lead_token"),), one=True))
    if not lead:
        log(f"OUTCOMES: no lead for conversation {conv}")
        return 404, {"ok": False, "error": "no matching lead"}
    text = transcript_text(d.get("transcript"))
    an = d.get("analysis") or {}
    if an.get("transcript_summary"):
        text += f"\n\n[Summary] {an['transcript_summary']}"
    booked = q("SELECT 1 FROM bookings WHERE lead_token=?", (lead["token"],), one=True) is not None
    outcome, note = classify_outcome(text, booked)
    q("UPDATE leads SET transcript=?, outcome=?, outcome_note=?, conversation_id=COALESCE(conversation_id, ?),"
      " status=CASE WHEN status='booked' THEN status ELSE ? END WHERE id=?",
      (text, outcome, note, conv, outcome if outcome != "booked" else "booked", lead["id"]))
    log(f"OUTCOMES: {lead['company']} -> {outcome} ({note})")
    return 200, {"ok": True, "lead_token": lead["token"], "outcome": outcome, "note": note}


# ---------------------------------------------------------------- UI
CSS = """
*{box-sizing:border-box}body{margin:0;background:#0b0f17;color:#e6e9ef;font:14px/1.45 -apple-system,Segoe UI,Inter,sans-serif}
.wrap{max-width:1360px;margin:0 auto;padding:24px}h1{margin:0 0 2px;font-size:22px}h2{font-size:15px;margin:28px 0 10px;color:#9aa4b2;text-transform:uppercase;letter-spacing:.06em}
.sub{color:#7d8799;margin-bottom:20px}.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:12px}
.kpi{background:#121826;border:1px solid #1e2636;border-radius:12px;padding:14px 16px}.kpi b{display:block;font-size:28px}.kpi span{color:#7d8799;font-size:12px;text-transform:uppercase}
.card{background:#121826;border:1px solid #1e2636;border-radius:12px;padding:16px}
form.run{display:grid;grid-template-columns:3fr 1fr .7fr .7fr auto;gap:10px;align-items:end}
label{font-size:12px;color:#7d8799;display:block;margin-bottom:4px}
input,textarea{width:100%;background:#0b0f17;border:1px solid #263047;color:#e6e9ef;border-radius:8px;padding:8px 10px;font:inherit}
textarea.csv{font:12px/1.4 ui-monospace,Menlo,monospace}
button{background:#4f7cff;color:#fff;border:0;border-radius:8px;padding:9px 14px;font-weight:600;cursor:pointer;white-space:nowrap}
button.ghost{background:#1e2636}button.warn{background:#b4533a}button:disabled{opacity:.5}
.grid{display:grid;grid-template-columns:2fr 1fr;gap:16px}.log{font:12px/1.5 ui-monospace,Menlo,monospace;color:#9fe0b0;height:190px;overflow:auto;white-space:pre-wrap;background:#070a10;border-radius:8px;padding:10px}
table{width:100%;border-collapse:collapse}th,td{padding:9px 8px;border-bottom:1px solid #1e2636;vertical-align:top;text-align:left}th{color:#7d8799;font-size:11px;text-transform:uppercase}
tr.main td{border-bottom:0}tr.sub td{padding-top:0}
.score{display:inline-block;min-width:38px;text-align:center;border-radius:6px;padding:3px 6px;font-weight:700}
.hot{background:#123d24;color:#5ee38c}.warm{background:#3d3312;color:#f1c84b}.cold{background:#3a1717;color:#ff7b7b}.none{background:#1e2636;color:#7d8799}
.st{display:inline-block;font-size:11px;padding:2px 8px;border-radius:99px;background:#1e2636;margin:0 4px 4px 0}.st.booked{background:#123d24;color:#5ee38c}.st.calling{background:#1b2d5c;color:#8fb0ff}
.st.emailed{background:#33244d;color:#c9a6ff}.st.interested{background:#3d3312;color:#f1c84b}.st.callback{background:#1b3a44;color:#7fd6e8}.st.not.interested,.st.not_interested{background:#3a1717;color:#ff7b7b}
details summary{cursor:pointer;color:#8fb0ff}pre{white-space:pre-wrap;margin:6px 0 0;color:#c4cad4;font:12px/1.4 inherit}.muted{color:#7d8799}a{color:#8fb0ff}
.row{display:flex;gap:6px}.row input{min-width:120px}.pulse{display:inline-block;width:8px;height:8px;border-radius:50%;background:#5ee38c;margin-right:6px;animation:p 1s infinite}@keyframes p{50%{opacity:.2}}
.pf{background:#0e1420;border:1px solid #1e2636;border-radius:10px;padding:10px 12px;display:grid;grid-template-columns:1.3fr 1.3fr 1fr;gap:14px}
.flag{display:inline-block;background:#2a1f12;color:#f1c84b;border-radius:6px;padding:2px 7px;margin:2px 4px 2px 0;font-size:12px}
.opener{border-left:3px solid #4f7cff;padding:4px 10px;color:#dfe6ff;font-style:italic}
.bar{height:6px;background:#1e2636;border-radius:3px;margin:2px 0 6px}.bar i{display:block;height:6px;background:#4f7cff;border-radius:3px}
"""
E = lambda s: html.escape(str(s if s is not None else ""))


def page(title, body, refresh=False):
    meta = '<meta http-equiv="refresh" content="2">' if refresh else ""
    return (f"<!doctype html><html><head><meta charset=utf-8><title>{E(title)}</title>{meta}"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><style>{CSS}</style></head>"
            f"<body><div class=wrap>{body}</div></body></html>")


def kpis():
    one = lambda sql: q(sql, one=True)[0]
    return {"leads": one("SELECT COUNT(*) FROM leads"),
            "hot": one("SELECT COUNT(*) FROM leads WHERE score>=70"),
            "analysed": one("SELECT COUNT(*) FROM leads WHERE analysis IS NOT NULL"),
            "called": one("SELECT COUNT(*) FROM leads WHERE conversation_id IS NOT NULL"),
            "contacted": one("SELECT COUNT(*) FROM leads WHERE status NOT IN ('new','ranked')"),
            "booked": one("SELECT COUNT(*) FROM bookings")}


def portfolio_cell(l):
    an = json.loads(l["analysis"]) if l["analysis"] else None
    form = (f"<form method=post action=/portfolio><input type=hidden name=id value={l['id']}>"
            f"<textarea class=csv name=csv rows=4 placeholder='ticker,qty,price,cost,sector'>{E(l['portfolio'] or '')}</textarea>"
            f"<div style='margin-top:6px'><button class=ghost>📊 Analyse</button></div></form>")
    if not an:
        return f"<div class=pf><div class=muted>📊 No portfolio yet - paste a CSV to analyse.</div><div></div><div>{form}</div></div>"
    flags = "".join(f"<span class=flag>⚑ {E(f['text'])}</span>" for f in an["flags"]) or "<span class=muted>No flags</span>"
    secs = "".join(f"<div style='font-size:12px'>{E(s)} <span class=muted>{w:.0f}%</span><div class=bar><i style='width:{min(100, w):.0f}%'></i></div></div>"
                   for s, w in list(an["sectors"].items())[:5])
    return (f"<div class=pf><div><b>📊 {E(gbp(an['total']))}</b> <span class=muted>· cash {an['cash_pct']:.0f}% · "
            f"top {E((an['top'] or {}).get('ticker', '-'))} {(an['top'] or {}).get('pct', 0):.0f}% · HHI {an['hhi']} "
            f"(~{an['effective_n']} eff.)</span><div style='margin-top:6px'>{flags}</div>"
            f"<div style='margin-top:8px' class=opener>“{E(l['talking_point'])}”</div></div>"
            f"<div>{secs}</div><div><details><summary>Edit CSV</summary>{form}</details>"
            f"<a href='/api/analysis/{E(l['token'])}' target=_blank style='font-size:12px'>/api/analysis/{E(l['token'])}</a></div></div>")


def dashboard():
    k = kpis()
    tiles = "".join(f"<div class=kpi><span>{n}</span><b>{k[key]}</b></div>" for n, key in
                    [("Leads", "leads"), ("Hot (70+)", "hot"), ("Analysed", "analysed"), ("Called", "called"),
                     ("Contacted", "contacted"), ("Booked", "booked")])
    last = q("SELECT offer FROM leads WHERE offer!='' ORDER BY id DESC LIMIT 1", one=True)
    offer = (last and last["offer"]) or (f"{SENDER_NAME} offers a free 30-minute portfolio review for UK founders and "
                                         "directors: concentration, cash drag, CGT and ISA/pension allowances.")
    busy = STATE["running"] or STATE["calling_all"]
    rows = []
    for l in q("SELECT * FROM leads ORDER BY score IS NULL, score DESC, id"):
        s = l["score"]
        cls = "none" if s is None else "hot" if s >= 70 else "warm" if s >= 40 else "cold"
        body = (l["body"] or "").replace("{booking_link}", booking_link(l))
        oc = l["outcome"] if l["outcome"] and l["outcome"] != l["status"] else ""
        rows.append(f"""<tr class=main><td><span class='score {cls}'>{'…' if s is None else s}</span></td>
<td><b>{E(l['company'])}</b><div class=muted>#{E(l['company_number'])} · {E(l['sic'])}{' · inc ' + E(l['incorporated']) if l['incorporated'] else ''}</div></td>
<td>{E(l['director'])}<div class=muted>{E(l['locality'])}</div></td><td style='max-width:230px'>{E(l['reason'])}</td>
<td style='max-width:260px'>{'<details><summary>'+E(l['subject'])+'</summary><pre>'+E(body)+'</pre></details>' if l['subject'] else '<span class=muted>scoring…</span>'}
<form method=post action=/email class=row style='margin-top:6px'><input type=hidden name=id value={l['id']}><input name=to type=email placeholder='email' value='{E(l['email'])}' required><button class=ghost>Email</button></form></td>
<td><form method=post action=/call class=row><input type=hidden name=id value={l['id']}><input name=phone placeholder='+447…' value='{E(l['phone'])}' required><button>📞 AI call</button></form>
{'<div class=muted style=font-size:11px>conv '+E(l['conversation_id'])+'</div>' if l['conversation_id'] else ''}</td>
<td><a href='/book/{E(l['token'])}' target=_blank>/book/{E(l['token'])}</a></td>
<td><span class='st {E(l['status'])}'>{E(l['status'])}</span>{f"<span class='st {E(oc)}'>{E(oc)}</span>" if oc else ''}
{'<div class=muted style=font-size:11px>'+E(l['outcome_note'])+'</div>' if l['outcome_note'] else ''}
{'<details><summary style=font-size:12px>transcript</summary><pre>'+E(l['transcript'])+'</pre></details>' if l['transcript'] else ''}</td></tr>
<tr class=sub><td></td><td colspan=7>{portfolio_cell(l)}</td></tr>""")
    table = ("<table><tr><th>Score</th><th>Company / client</th><th>Director</th><th>Why</th><th>Email draft</th><th>Call</th><th>Booking link</th><th>Status / outcome</th></tr>"
             + "".join(rows) + "</table>") if rows else "<p class=muted>No leads yet. Describe your offer and hit Find & rank, or import Alfrd data.</p>"
    bk = q("SELECT b.*, l.company FROM bookings b JOIN leads l ON l.token=b.lead_token ORDER BY start")
    btable = ("<table><tr><th>When (UK)</th><th>Company</th><th>Who</th><th>Email</th><th>Calendar</th></tr>" + "".join(
        f"<tr><td>{E(dt.datetime.fromisoformat(b['start']).astimezone(TZ).strftime('%a %d %b, %H:%M'))}</td><td>{E(b['company'])}</td>"
        f"<td>{E(b['name'])}</td><td>{E(b['email'])}</td><td><a href='/ics/{b['id']}'>.ics</a></td></tr>" for b in bk)
        + "</table>") if bk else "<p class=muted>No meetings booked yet.</p>"
    hot_ready = q("SELECT COUNT(*) FROM leads WHERE score>=70 AND analysis IS NOT NULL AND phone IS NOT NULL AND phone!=''"
                  " AND status NOT IN ('booked','calling')", one=True)[0]
    n_bulk = min(CALL_CAP, hot_ready)
    status = ("<span class=pulse></span>agent running…" if STATE["running"] else
              "<span class=pulse></span>bulk calling…" if STATE["calling_all"] else ("demo mode" if DEMO else "idle"))
    return page("Setter", f"""
<h1>Setter</h1><div class=sub>Agents in the Middle · Prospector → Scorer → Portfolio Analyst → Caller → Booker → Outcomes · <span class=muted>{status}</span></div>
<div class=kpis>{tiles}</div>
<h2>Run the agent</h2>
<div class=grid><div class=card><form class=run method=post action=/run>
<div><label>Your offer</label><textarea name=offer rows=2>{E(offer)}</textarea></div>
<div><label>SIC code(s)</label><input name=sic value='69201'></div>
<div><label>Incorporated in last N days</label><input name=days type=number value=90></div>
<div><label>Max leads</label><input name=max type=number value=8></div>
<div><button {'disabled' if STATE['running'] else ''}>Find &amp; rank customers</button></div></form>
<form method=post action=/call-all style='margin-top:12px' onsubmit="return confirm('Place {n_bulk} real AI phone call(s) to 70+ leads with portfolios, {CALL_GAP}s apart (max {CALL_CAP})?')">
<button class=warn {'disabled' if busy or not n_bulk else ''}>📞 Call all 70+ with portfolios ({n_bulk})</button>
<span class=muted style='font-size:12px;margin-left:8px'>asks to confirm · {CALL_GAP}s between calls · cap {CALL_CAP}</span></form>
<details style='margin-top:12px'><summary>Import Alfrd client/positions CSV</summary>
<form method=post action=/import style='margin-top:8px'><label>Positions CSV (any column names: client id, ticker/ISIN, units, price or value, book cost, sector)</label>
<textarea class=csv name=positions rows=5></textarea><label style='margin-top:6px'>Clients CSV (optional: client id, name, phone, email)</label>
<textarea class=csv name=clients rows=3></textarea><div style='margin-top:6px'><button class=ghost>Import &amp; analyse</button></div></form></details></div>
<div class=card><label>Agent log</label><div class=log id=log>{E(chr(10).join(STATE['log'][-50:])) or 'waiting…'}</div></div></div>
<h2>Ranked pipeline</h2><div class=card>{table}</div>
<h2>Booked meetings</h2><div class=card>{btable}</div>
<script>var l=document.getElementById('log');l.scrollTop=l.scrollHeight</script>""", refresh=busy)


def booking_page(lead):
    return page(f"Book a review - {lead['company']}", f"""
<div style='max-width:560px;margin:40px auto'><h1>Book a 30-minute portfolio review</h1>
<div class=sub>Hi {E(lead['first_name'])} - pick a time to talk with {E(SENDER_NAME)}. All times UK (Europe/London).</div>
<div class=card><div id=slots class=muted>Loading slots…</div>
<div style='display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:14px'>
<div><label>Name</label><input id=name value='{E(lead['director'])}'></div>
<div><label>Email</label><input id=email type=email value='{E(lead['email'])}'></div></div>
<div style='margin-top:14px'><button id=go disabled>Confirm booking</button></div><div id=msg style='margin-top:12px'></div></div></div>
<script>
let pick=null;const T={json.dumps(lead['token'])};
fetch('/api/slots').then(r=>r.json()).then(d=>{{const el=document.getElementById('slots');el.innerHTML='';let day='';
d.slots.forEach(s=>{{const dd=s.label.slice(0,10);if(dd!==day){{day=dd;const h=document.createElement('div');h.textContent=dd;h.style.margin='10px 0 6px';h.style.color='#9aa4b2';el.appendChild(h)}}
const b=document.createElement('button');b.className='ghost';b.style.margin='0 6px 6px 0';b.textContent=s.label.slice(11);
b.onclick=()=>{{document.querySelectorAll('#slots button').forEach(x=>x.style.background='');b.style.background='#4f7cff';pick=s.start;document.getElementById('go').disabled=false}};el.appendChild(b)}});
if(!d.slots.length)el.textContent='No free slots this week.'}});
document.getElementById('go').onclick=()=>fetch('/api/book',{{method:'POST',headers:{{'Content-Type':'application/json'}},
body:JSON.stringify({{lead_token:T,start:pick,name:document.getElementById('name').value,email:document.getElementById('email').value}})}})
.then(r=>r.json()).then(d=>{{const m=document.getElementById('msg');if(d.ok){{document.querySelector('.card').innerHTML=
'<h2 style=color:#5ee38c>Booked ✓</h2><p>'+d.label+' (UK time)</p><a href=\"/ics/'+d.booking_id+'\"><button>Add to calendar (.ics)</button></a>'}}
else m.innerHTML='<span style=color:#ff7b7b>'+d.error+' - please pick another time.</span>'}})
</script>""")


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, obj):
        self.send(code, json.dumps(obj), "application/json")

    def redirect(self, to="/"):
        self.send(303, "", extra={"Location": to})

    def read(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        if "json" in (self.headers.get("Content-Type") or "") or raw.lstrip().startswith("{"):
            try:
                return raw, json.loads(raw or "{}")
            except Exception:
                return raw, {}
        return raw, {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def lead_from(self, d):
        return q("SELECT * FROM leads WHERE id=? OR token=?", (d.get("id"), d.get("lead_token")), one=True)

    def do_GET(self):
        try:
            p = urllib.parse.urlparse(self.path).path
            if p == "/":
                return self.send(200, dashboard())
            if p == "/api/slots":
                return self.json(200, {"slots": free_slots(), "timezone": "Europe/London"})
            if p.startswith("/api/analysis/"):
                lead = q("SELECT * FROM leads WHERE token=?", (p.rsplit("/", 1)[1],), one=True)
                return self.json(200, analysis_payload(lead)) if lead else self.json(404, {"error": "unknown lead_token"})
            if p == "/api/state":
                leads = [dict(r) for r in q("SELECT id,token,company,director,score,reason,status,outcome,outcome_note,"
                                            "conversation_id,talking_point,phone FROM leads ORDER BY score IS NULL, score DESC")]
                return self.json(200, {"running": STATE["running"], "calling_all": STATE["calling_all"],
                                       "kpis": kpis(), "leads": leads, "log": STATE["log"][-25:]})
            if p.startswith("/book/"):
                lead = q("SELECT * FROM leads WHERE token=?", (p[6:],), one=True)
                return self.send(200, booking_page(lead)) if lead else self.send(404, page("Not found", "<h1>Link not found</h1>"))
            if p.startswith("/ics/"):
                c = ics(p[5:])
                return self.send(200, c, "text/calendar", {"Content-Disposition": "attachment; filename=setter-review.ics"}) if c \
                    else self.send(404, "not found", "text/plain")
            self.send(404, "not found", "text/plain")
        except Exception as e:
            self.send(500, f"error: {e}", "text/plain")

    def do_POST(self):
        try:
            p = urllib.parse.urlparse(self.path).path
            raw, d = self.read()
            api = p.startswith("/api/")
            done = lambda obj: self.json(200, obj) if api else self.redirect()
            if p in ("/run", "/api/run"):
                if not STATE["running"]:
                    args = (d.get("offer") or "Free 30-minute portfolio review", (d.get("sic") or "69201").strip(),
                            int(d.get("days") or 90), max(1, min(100, int(d.get("max") or 8))))
                    STATE["running"] = True
                    threading.Thread(target=run_agent, args=args, daemon=True).start()
                return done({"ok": True, "running": True})
            if p in ("/call", "/api/call"):
                lead = self.lead_from(d)
                if not lead:
                    return self.json(404, {"ok": False, "error": "lead not found"})
                phone = (d.get("phone") or d.get("to_number") or lead["phone"] or "").strip()
                if not phone:
                    return self.json(400, {"ok": False, "error": "phone required"})
                return done({"ok": True, "conversation_id": ai_call(lead, phone)})
            if p in ("/call-all", "/api/call-all"):
                if not STATE["calling_all"]:
                    STATE["calling_all"] = True
                    threading.Thread(target=call_all_hot, daemon=True).start()
                return done({"ok": True, "calling_all": True})
            if p in ("/email", "/api/email"):
                lead = self.lead_from(d)
                if not lead:
                    return self.json(404, {"ok": False, "error": "lead not found"})
                return done({"ok": True, "sent": send_email(lead, (d.get("to") or "").strip())})
            if p in ("/portfolio", "/api/portfolio"):
                lead = self.lead_from(d)
                if not lead:
                    return self.json(404, {"ok": False, "error": "lead not found"})
                q("UPDATE leads SET portfolio=?, analysis=NULL WHERE id=?", (d.get("csv") or "", lead["id"]))
                an = analyse_lead(lead["id"])
                if not an and api:
                    return self.json(400, {"ok": False, "error": "no readable positions (need ticker,qty,price,cost,sector)"})
                return done(analysis_payload(q("SELECT * FROM leads WHERE id=?", (lead["id"],), one=True)) | {"ok": True})
            if p in ("/import", "/api/import"):
                pos = list(csv.DictReader(io.StringIO((d.get("positions") or "").strip())))
                cl = list(csv.DictReader(io.StringIO((d.get("clients") or "").strip()))) if (d.get("clients") or "").strip() else None
                rep = import_alfrd(pos, cl, offer=d.get("offer") or "")
                log(f"IMPORT: {rep['clients']} client(s), {rep['positions']} position(s); mapping {rep['positions_mapping']}")
                analyse_pending()
                score_all(d.get("offer") or "Free 30-minute portfolio review")
                return done({"ok": True, **rep})
            if p == "/api/book":
                code, res = book(d.get("lead_token", ""), d.get("start", ""), d.get("name", ""), d.get("email", ""))
                return self.json(code, res)
            if p == "/api/call-result":
                if not verify_signature(raw, self.headers.get("ElevenLabs-Signature")):
                    return self.json(401, {"ok": False, "error": "bad signature"})
                code, res = handle_call_result(d)
                return self.json(code, res)
            self.send(404, "not found", "text/plain")
        except Exception as e:
            self.json(500, {"ok": False, "error": str(e)})


AGENT_PROMPT = """You are Alex, a warm, concise assistant calling on behalf of {SENDER}, who runs 30-minute portfolio reviews.
You are speaking to {{first_name}} ({{company}}).

What we know (from their portfolio, prepared before the call):
- Summary: {{portfolio_summary}}
- Key observation: {{key_risk}}
- All observations: {{all_flags}}
- Why we're calling: {{offer}}

OPENING: After confirming you're speaking to {{first_name}} and saying you're Alex calling for {SENDER},
open with this line, in your own natural voice: "{{talking_point}}"

COMPLIANCE - NON-NEGOTIABLE:
- Share observations only. You do NOT give financial advice or personal recommendations.
- Never tell them to buy, sell, hold, move or switch anything; never name products or predict returns.
- If they ask "what should I do?", say: "That's exactly what {SENDER} would go through with you in the review -
  I'm not able to give advice myself."
- If they ask how you know, say it's from the portfolio information they shared with us.

GOAL: book a 30-minute portfolio review with {SENDER}. Keep the call under 3 minutes.
1. When they're open to it, call get_slots and offer two or three options (day and time, UK time).
   Only offer times returned by get_slots - never invent one.
2. When they choose, call book_slot with lead_token "{{lead_token}}", the chosen slot's exact "start"
   value, their name, and their email if they give it (spell it back to check).
3. Confirm the booked time out loud, e.g. "Lovely - you're booked for Tuesday the 9th at 10:30 UK time
   with {SENDER}. You'll get a calendar invite." Then thank them and end the call.
If book_slot says the slot is taken, offer the next free slots and try again.
You can call get_analysis with lead_token "{{lead_token}}" if you need more detail on a holding.
If they're not interested, thank them politely and end. Never be pushy.

Webhook tools to create in the ElevenLabs agent:
- get_slots     GET  {BASE}/api/slots
- book_slot     POST {BASE}/api/book            JSON {lead_token, start, name, email}
- get_analysis  GET  {BASE}/api/analysis/{lead_token}
Post-call webhook (Settings -> Webhooks): POST {BASE}/api/call-result"""


def banner():
    print(f"""
================ SETTER ================
Env vars (all optional - every integration has an offline fallback):
  CH_API_KEY                 Companies House REST API key (Basic auth username)
  ANTHROPIC_API_KEY          Claude: scoring, portfolio openers, call outcomes
  MODEL                      Claude model (current: {MODEL})
  ELEVENLABS_API_KEY         ElevenLabs key (xi-api-key)
  ELEVENLABS_AGENT_ID        Conversational AI agent id
  ELEVENLABS_PHONE_ID        agent_phone_number_id (Twilio number imported into ElevenLabs)
  ELEVENLABS_WEBHOOK_SECRET  verifies the post-call webhook signature (optional)
  SMTP_USER / SMTP_PASS      (SMTP_HOST, SMTP_PORT default smtp.gmail.com:465)
  SENDER_NAME                who the agent calls for (current: {SENDER_NAME})
  BASE_URL                   public URL for links + webhooks (current: {BASE_URL})
  PORT ({PORT})  CALL_GAP ({CALL_GAP}s)  DEMO=1 streams demo leads + auto-books one hot lead
Live: CH={'yes' if ENV('CH_API_KEY') else 'demo'}  Claude={'yes' if ENV('ANTHROPIC_API_KEY') else 'heuristic'}  \
ElevenLabs={'yes' if ENV('ELEVENLABS_API_KEY') else 'simulated'}  SMTP={'yes' if ENV('SMTP_USER') else 'simulated'}

------- ElevenLabs agent system prompt -------
{AGENT_PROMPT.replace('{SENDER}', SENDER_NAME).replace('{BASE}', BASE_URL)}
----------------------------------------------
Dashboard: http://localhost:{PORT}/
""", flush=True)


def cli_import(args):
    dry = "--dry-run" in args
    files = [a for a in args if not a.startswith("--")]
    if not files:
        print("usage: python3 setter.py import positions.csv [clients.csv] [--dry-run]")
        return 2
    pos = read_table(files[0])
    cl = read_table(files[1]) if len(files) > 1 else None
    print(f"positions columns: {list(pos[0].keys()) if pos else []}")
    if cl:
        print(f"clients columns:   {list(cl[0].keys())}")
    rep = import_alfrd(pos, cl, dry_run=dry)
    print(json.dumps(rep, indent=2))
    if not dry:
        analyse_pending()
        score_all("Free 30-minute portfolio review")
        for r in q("SELECT company, score, talking_point FROM leads WHERE company_number LIKE 'ALFRD-%' ORDER BY score DESC"):
            print(f"  {r['score']:>3}  {r['company']}: {r['talking_point']}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "import":
        sys.exit(cli_import(sys.argv[2:]))
    banner()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("bye")
