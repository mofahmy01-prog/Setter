# Setter

An agentic appointment-setting desk for UK wealth and finance firms, built for the
**Alfrd x Cognition "Agents in the Middle"** finance track.

Setter finds prospects, ranks them, analyses their portfolios, phones them with an AI voice
agent that opens with a relevant observation, and books a 30-minute portfolio review on the
call. It is one Python file, uses only the standard library, and needs no paid SaaS.

```
PROSPECTOR -> SCORER -> PORTFOLIO ANALYST -> CALLER (voice + email) -> BOOKER -> OUTCOMES
```

## Quick start

```bash
python3 setter.py            # open http://localhost:8000
DEMO=1 python3 setter.py     # demo mode: leads stream in, get analysed, one hot lead books itself
```

Needs Python 3.9 or later. Nothing to install.

Every API key is optional. Each integration is wrapped in `try/except` and has an offline
fallback (demo leads, heuristic scoring, template openers, simulated calls and email), so the
demo never breaks.

## The agents

| Agent | What it does | Without keys |
|---|---|---|
| **Prospector** | Searches Companies House (`/advanced-search/companies`) by SIC code and incorporation date, then gets the active director from `/company/{n}/officers` | 8 realistic demo leads |
| **Scorer** | Sends leads to Claude in batches of 10 with your offer. Gets back a score (0-100), a one-line reason and an email draft, and ranks by score | Heuristic based on company age, or portfolio flags for imported clients |
| **Portfolio Analyst** | Analyses each lead's holdings (see below) and has Claude write one spoken opener of 35 words or fewer | Template openers |
| **Caller** | Places an ElevenLabs outbound call over Twilio with the portfolio context as dynamic variables. Email via SMTP is a second channel | Simulated call or email |
| **Booker** | Native booking: weekday slots 9:00-17:00, 30 minutes, next 7 days, Europe/London. `bookings.start` is `UNIQUE`, so a slot can't be double-booked | Always on |
| **Outcomes** | Receives the ElevenLabs post-call webhook, stores the transcript and has Claude classify the call as booked, interested, callback or not interested | Keyword classifier |

### Portfolio analysis

Portfolios are stored per lead as CSV: `ticker,qty,price,cost,sector`. `cost` is the average
cost per unit. Cash is a row with ticker `CASH` and sector `Cash`.

`analyse_portfolio()` calculates the total value, cash %, top holding %, sector weights,
HHI diversification (with an effective number of positions) and unrealised gain or loss per position.

It raises these flags:

| Flag | Rule |
|---|---|
| Single stock | one holding is more than 25% of the portfolio |
| Sector | one sector is more than 50% |
| Cash | cash is more than 20% |
| Losses | positions below cost (possible tax-loss harvesting) |
| Gains | unrealised gains over £50k (CGT and ISA/pension planning) |

Flags are ranked by how far each one exceeds its threshold. The opener is written from the top flag.
It must be an **observation, never advice**. A Claude opener that is over 35 words or uses
buy, sell, should, recommend or advise is replaced by a template.

### Importing Alfrd data

The importer recognises common column names (client id, ticker/ISIN/security, units, price or
market value, book cost, sector or asset class, name, phone, email). It creates one lead per
client, then analyses and scores them.

```bash
python3 setter.py import positions.csv clients.csv --dry-run   # show the column mapping only
python3 setter.py import positions.csv clients.csv             # import, analyse and score
```

You can also paste CSV into the dashboard (**Import Alfrd client/positions CSV**) or `POST /api/import`.
CSV and JSON files are supported; save `.xlsx` as CSV first.

## Dashboard

- KPI tiles: Leads, Hot (70+), Analysed, Called, Contacted, Booked
- Run form (offer, SIC, days, max) with a live agent log. The page refreshes every 2s while the agent runs
- Ranked pipeline: colour-coded score, reason, email draft, **📞 AI call** with a phone field, booking link, status, and the outcome with its transcript
- A **📊 panel** per lead: value, cash, top holding, HHI, flags, sector bars, the opener, and a paste-CSV form with an **Analyse** button
- **Call all 70+ with portfolios**: asks for confirmation, waits 30s between calls (`CALL_GAP`) and stops at 10
- Booked meetings table with `.ics` downloads

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/slots` | `{slots:[{start,label}]}`, the voice agent's `get_slots` tool |
| `POST` | `/api/book` | `{lead_token,start,name,email}`, the voice agent's `book_slot` tool. Returns 409 if the slot is taken |
| `GET` | `/api/analysis/<token>` | Summary, key risk, talking point, all flags, sector weights and positions |
| `POST` | `/api/call-result` | ElevenLabs post-call webhook. Checks the signature if `ELEVENLABS_WEBHOOK_SECRET` is set |
| `POST` | `/api/run` | Starts the agent: `{offer,sic,days,max}` |
| `POST` | `/api/portfolio` | `{lead_token,csv}`: save and analyse a portfolio |
| `POST` | `/api/import` | `{positions,clients}`: CSV text to import |
| `POST` | `/api/call` / `/api/call-all` / `/api/email` | Outreach |
| `GET` | `/api/state` | KPIs, leads and log as JSON |
| `GET` | `/book/<token>` / `/ics/<id>` | Booking page and calendar invite |

## Environment variables

| Variable | Purpose |
|---|---|
| `CH_API_KEY` | Companies House REST API key (free; sent as the Basic auth username) |
| `ANTHROPIC_API_KEY` | Claude: scoring, openers and call outcomes |
| `MODEL` | Claude model (default `claude-sonnet-5-5`) |
| `ELEVENLABS_API_KEY` | ElevenLabs key (`xi-api-key`) |
| `ELEVENLABS_AGENT_ID` | Conversational AI agent id |
| `ELEVENLABS_PHONE_ID` | `agent_phone_number_id` of the Twilio number imported into ElevenLabs |
| `ELEVENLABS_WEBHOOK_SECRET` | Optional. Rejects unsigned post-call webhooks |
| `SMTP_USER`, `SMTP_PASS` | Email sending (`SMTP_HOST`/`SMTP_PORT`, default `smtp.gmail.com:465`) |
| `SENDER_NAME` | Who the agent calls for (default `Mohammed`) |
| `BASE_URL` | Public URL for booking links, tools and webhooks (default `http://localhost:8000`) |
| `PORT`, `CALL_GAP`, `SETTER_DB` | Port (8000), seconds between bulk calls (30), SQLite path (`setter.db`) |
| `DEMO=1` | Streams demo leads every 0.7s with sample portfolios; the top hot lead auto-books after 5s |

## ElevenLabs setup

1. Create a Conversational AI agent and paste in the system prompt that `setter.py` prints when it starts.
   In it, Alex calls for Mohammed, opens with `{{talking_point}}`, gives observations only (no advice),
   books a 30-minute review using `get_slots` and then `book_slot`, and confirms the time out loud.
2. Add three webhook tools:
   - `get_slots`: `GET {BASE_URL}/api/slots`
   - `book_slot`: `POST {BASE_URL}/api/book` with JSON body `{lead_token, start, name, email}`
   - `get_analysis`: `GET {BASE_URL}/api/analysis/{lead_token}`
3. Set the post-call webhook to `POST {BASE_URL}/api/call-result`.
4. Import a Twilio number into ElevenLabs and set `ELEVENLABS_PHONE_ID`.

Each call receives these dynamic variables: `first_name, company, offer, reason, lead_token,
booking_link, portfolio_summary, key_risk, talking_point, all_flags`.

ElevenLabs must be able to reach your server, so expose it (for example `ngrok http 8000`) and set `BASE_URL`.

## Test the loop with curl

```bash
python3 setter.py &
curl -X POST localhost:8000/api/run -H 'Content-Type: application/json' \
  -d '{"offer":"Free 30-minute portfolio review","sic":"69201","days":90,"max":8}'
curl localhost:8000/api/state                      # leads ranked and analysed
TOKEN=...                                          # a lead token from /api/state
curl localhost:8000/api/analysis/$TOKEN
START=$(curl -s localhost:8000/api/slots | python3 -c 'import sys,json;print(json.load(sys.stdin)["slots"][0]["start"])')
curl -X POST localhost:8000/api/book -H 'Content-Type: application/json' \
  -d "{\"lead_token\":\"$TOKEN\",\"start\":\"$START\",\"name\":\"Test\",\"email\":\"t@example.com\"}"
curl localhost:8000/api/state                      # kpis.booked == 1
```

## Compliance

The voice agent and the openers share observations only. They never recommend buying or
selling, name products or predict returns. Questions asking for advice are deferred to the
review with a qualified adviser. Demo leads use fictional numbers in Ofcom's drama range
(07700 900xxx); use your own numbers when ElevenLabs is live.
