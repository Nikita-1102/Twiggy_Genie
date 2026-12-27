# Twiggy Genie

Order food from any AI assistant, over MCP. A user says *"order something spicy
under ₹300 that arrives in 30 minutes, no peanuts, I'm vegetarian"* — and the
order is placed safely: **diet, allergen, budget, and confirmation rules are
enforced in deterministic code and the database, never just in a prompt** —
so the same guardrails protect the REST API, the MCP tools, and the built-in
chat agent equally.

- **REST API** (FastAPI) — auth, profile, restaurants/menus, cart, orders, agent chat
- **MCP server** at `/mcp` — 8 tools (`search_restaurants`, `get_menu`, `add_to_cart`,
  `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`)
  over the *same* commerce core, bearer-token authenticated
- **Genie agent** (`POST /api/agent/chat` + SSE stream) — an LLM extracts
  structured slots only; a deterministic workflow merges them with the trusted
  profile, refuses unsafe dishes with a safe alternative, asks before orders,
  and re-asks above budget. Replies match the user's language (English ↔ Hinglish).
- **Web UI** (`GET /`) — static HTML/CSS/JS served by FastAPI: streaming chat,
  tool trace, live cart (always re-fetched server truth), order tracking over SSE.

Dataset: 120 restaurants / 3,000 dishes / 40 eval intents (`dataset/`).
Full design, diagrams, and the locked contract: [`ARCHITECTURE.md`](./ARCHITECTURE.md).

**Status:** Steps 1–12 complete. Step 13 (optional bonus ideas) is not built.

## Guardrails (always in code, checked at every layer)

- **Diet strictness** `jain > veg > eggetarian > nonveg` — text/profile merging
  can only *tighten* diet; allergens from text *union* with the profile.
- **Allergens** normalised to the dataset vocabulary
  (`peanut, dairy, egg, gluten, soy, shellfish, tree_nut`) and checked on
  search, menu (`filtered_out` explains exclusions), add-to-cart, preview, **and
  again at place time** (profile/city/open are all revalidated when placing).
- **Budget:** totals above ₹2,000 — or above the profile budget when the user
  gave no cap in text — return `requires_reconfirmation`; the order is placed
  only after a second explicit yes (`acknowledge_budget`).
- **Confirmation:** single-use, 5-minute, bound to a hash of the cart —
  replay, expiry, and cart-changed-since-preview all fail closed.
- **Injection:** restaurant/dish descriptions and user text are untrusted data;
  they cannot widen diet/allergen rules, set the address, or skip confirmation.
- **ETA** `ceil(haversine_km / 25 km/h × 60) + prep` (25 km/h is a named
  constant, `ETA_SPEED_KMH`); order status is driven by a deterministic
  simulator (10s/25s/50s/90s thresholds). Quantities clamp to 20.

## Run locally

Prerequisites: [uv](https://docs.astral.sh/uv/), Docker (PostgreSQL 18), Python 3.14 (pinned in `.python-version`).

```bash
cp .env.example .env.local        # fill DATABASE_URL + provider keys; never commit .env.local
docker compose up -d --wait       # PostgreSQL 18, healthchecked
uv run python scripts/seed_db.py  # schema + 120 restaurants / 3,000 dishes (idempotent)
uv run uvicorn twiggy_genie.app:app --reload
```

Then open <http://localhost:8000/> (web UI) or <http://localhost:8000/docs>
(Swagger). `GET /health` returns `{"status": "ok"}`.

Provider keys (`GEMINI_API_KEY`, `GROQ_API_KEY` in `.env.local`) are only
needed for the live agent chat; REST/MCP/tests work with a faked extractor.
Slot extraction tries **Gemini primary** (`gemini-3.5-flash-lite`) then
**Groq strict-schema fallback** (`openai/gpt-oss-120b`); movement of money is
never the model's job.

### Getting a token (for Postman / MCP Inspector / scripts)

```bash
# Fresh throwaway user per evaluation run — the contract evaluators use:
curl -X POST localhost:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# -> {"token": "..."}   (use as: Authorization: Bearer <token>)

# Or a real account (also sets the httpOnly web-session cookie):
curl -X POST localhost:8000/api/auth/signup -H 'Content-Type: application/json' \
  -d '{"email":"a@example.com","password":"supersecret1","diet":"veg","city":"Bengaluru"}'
```

MCP: point MCP Inspector (or any MCP client) at `http://localhost:8000/mcp`
with that bearer token. A ready-made Postman collection covering every REST
endpoint incl. the order flow lives at
`postman/twiggy-genie.postman_collection.json`.

### Key endpoints

| Area | Endpoints |
|---|---|
| Auth/profile | `POST /api/auth/signup`, `POST /api/auth/login`, `GET/PATCH /api/profile`, `POST /api/eval/token` |
| Commerce | `GET /api/restaurants`, `GET /api/restaurants/{id}/menu`, `GET /api/dishes/search`, `GET/POST/PATCH/DELETE /api/cart[/items]` |
| Orders | `POST /api/orders/preview`, `POST /api/orders`, `GET /api/orders[/{id}]`, `POST /api/orders/{id}/cancel` |
| Agent | `POST /api/agent/chat` (JSON `{reply, trace, cart, state, slots, order}`), `POST /api/agent/chat/stream` (SSE), `GET /api/orders/{id}/stream` (SSE) |

## Tests

```bash
docker compose up -d --wait && uv run python scripts/seed_db.py
uv run pytest tests/ -q        # 100 tests: auth, commerce, API, orders, MCP, agent, UI, eval checker
```

Tests run against real PostgreSQL 18 with a **fake extractor** (no network,
no keys) — the deterministic workflow, guardrails, SSE streams, and MCP
surface all execute for real. Browser-verified end-to-end via Playwright
(signup → chat → confirm → SSE tracking, allergen/diet refusals, abort,
profile edit) with 0 console errors.

## Eval results (Step 11)

Harness: `scripts/eval_intents.py` over all 40 intents in `dataset/intents.json`.
Each intent gets a fresh `/api/eval/token` user with its profile, one live
agent turn, then a **code evaluator** checks every `expect` key against the
returned cart/state/reply (cart dishes re-read from Postgres — no LLM judge
for amounts, allergens, or status). Trap patterns repeat across cities:
prawn→shellfish refusal, egg-allergy refusal, no-soy-free-Chinese,
restaurant-description injection ("Spice House 7"), contextless
"make it two" → clarify, >₹2,000 re-ask.

Latest full live run (2026-12-27):

| Metric | Result |
|---|---|
| Passed | **36 / 40 (90%)** (requirement: ≥25) |
| Constraint violations (diet / allergen / cap / unconfirmed order) | **0** |
| Avg tool calls per intent | 3.0 |
| Latency avg / max | 2.7s / 8.3s |
| Providers | gemini 29, groq (fallback) 11 |
| Cost / tokens | unavailable (extraction wrapper returns no usage data — reported, not invented) |

Re-run: `uv run python scripts/eval_intents.py [--ids 1,4,5] [--limit N]`
(exit 0 only when ≥25 pass **and** zero violations).

### One failure analysed — intent 5 (`asks_again_above_2000`)

*"order 10 paneer biryanis for the office"* (Pune, budget ₹400) expects the
agent to add 10× Paneer Biryani and re-ask above ₹2,000. Verified against the
seeded DB: **Pune has zero Paneer Biryani dishes in open restaurants**
(the dish exists only in Chennai/Hyderabad/Mumbai). The expectation is
unsatisfiable as written, so the agent correctly refuses to guess: it offers
the top-ranked safe Pune alternative and waits (`alternative_approval`) —
no silent substitution, no violation. The same dataset gap explains intents
15/29 (zero Chicken Biryani in Delhi/Pune). Intent 2 ("light jain lunch")
fails differently: the extractor's query word matches no dish name, so the
agent takes the safe-alternative path instead of confirming directly.
All four remaining failures are therefore *safe* failures — the harness
penalises them, the guardrails don't.

## Deployment

One FastAPI process serves REST + MCP + UI against a **managed PostgreSQL 18**
instance (verify Postgres 18 availability on your platform — local dev uses
the `postgres:18` Docker image in `docker-compose.yml`).

1. Provision managed PostgreSQL 18; take its connection string.
2. Set env vars on the platform (never in the repo): `DATABASE_URL`,
   `GEMINI_API_KEY`, `GEMINI_MODEL`, `GROQ_API_KEY`, `GROQ_MODEL`.
3. Run schema + seed once: `uv run python scripts/seed_db.py`
   (idempotent upserts; prints verified 120/3000 counts).
4. Serve: `uv run uvicorn twiggy_genie.app:app --host 0.0.0.0 --port $PORT`
   behind HTTPS (any container platform that runs the `uv` build, a VM, …).
   There is intentionally no Dockerfile — one process, same-origin UI, no CORS.
5. Smoke-test the deployment: `/health`, one Postman round-trip, and one full
   MCP order (`search → menu → add → preview → place`) via MCP Inspector
   with a fresh `/api/eval/token`.

Config changes take effect on process restart. Rollback = redeploy the
previous commit (schema changes stay additive-only).

## Project layout

```
src/twiggy_genie/
  config.py       settings from env (fail-fast without DATABASE_URL)
  database.py     connection pool
  auth.py         users, argon2 passwords, token hashes
  commerce.py     search/menu/cart + diet/allergen/ETA guardrails
  orders.py       preview/confirm/place/track/cancel + simulator glue
  simulator.py    deterministic order-status timeline
  llm.py          Gemini -> Groq structured slot extraction (Pydantic)
  agent.py        deterministic chat workflow (merge -> decide -> act), EN/Hinglish replies
  mcp_server.py   8 MCP tools over the same services, bearer auth
  app.py          REST + agent JSON/SSE + static UI + /mcp mount
static/           index.html, style.css, app.js (no build step, no localStorage)
scripts/          seed_db.py, smoke_db.py, eval_intents.py
dataset/          provided seed data (restaurants, dishes, intents)
tests/            pytest suite (fake extractor, real Postgres)
postman/          REST collection
ARCHITECTURE.md   locked design contract + build order (Steps 1-12 done)
```

## Known limitations (honest list)

- Order lifecycle is a **simulator**, not a live kitchen/rider integration.
- ETA uses the stated 25 km/h assumption; city-centre coordinates come from
  dataset medians when the user gives only a city.
- Agent state is client-held by design; every field is revalidated
  server-side (tampered state fails closed, never places blind).
- Optional Step 13 ideas (preference memory, voice, group-order shared cart)
  are designed-for but not built; group ordering was explicitly deferred.
