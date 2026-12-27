# Twiggy Genie

**Food ordering for any AI assistant, over MCP.** A user says *"order something
spicy under ₹300 that arrives in 30 minutes, no peanuts, I'm vegetarian"* and
the order is placed safely: **diet, allergen, budget, and confirmation rules
are enforced in deterministic code and the database — never only in a prompt** —
so the same guardrails protect every entry point (REST API, MCP tools, and the
built-in chat agent) equally.

## Overview

Twiggy Genie serves three interfaces over **one commerce core** (search, cart,
orders) backed by PostgreSQL 18:

| Surface | Description |
|---|---|
| **MCP server** (`/mcp`) | 8 typed tools with per-user bearer authentication, so any MCP-capable assistant (Claude, ChatGPT, Cursor, …) can order on a user's behalf |
| **REST API** (FastAPI) | Auth, profile, restaurants/menus, cart, orders, and agent chat |
| **Web application** (`GET /`) | Chat agent with streaming replies, a live tool-call trace, a cart panel that always shows server truth, and SSE order tracking |

Seeded dataset: **120 restaurants, 3,000 dishes, 40 evaluation intents**
(`dataset/`). Full design, diagrams, and interface contracts:
[`ARCHITECTURE.md`](./ARCHITECTURE.md).

## How the agent works

The Genie agent is a **deterministic workflow with an LLM at the edges**, not a
free-roaming agent loop:

1. **Understand** — one structured LLM call (temperature 0) extracts slots
   (dish/cuisine, spice, budget, ETA, quantity, stated diet/allergens) into a
   validated Pydantic model. The model never answers the user and never moves
   money. Provider order: Gemini (`gemini-3.5-flash-lite`) primary, Groq
   (`openai/gpt-oss-120b`, strict JSON schema) fallback.
2. **Merge constraints** — slots are intersected with the trusted profile:
   allergens union (profile ∪ text, normalised to the dataset vocabulary);
   diet can only tighten (`jain > veg > eggetarian > nonveg`).
3. **Decide** — vague requests get one clarifying question; a requested dish
   that breaks diet/allergen rules is refused with a safe alternative offered
   for approval; clear requests go search → add to cart → preview → explicit
   user confirmation.
4. **Generate** — the reply is drafted deterministically in code (facts,
   amounts, IDs). The model may extract, never invent.

Two user-facing behaviours sit on top of this workflow:

- **Reply language matching.** Replies follow the language of the user's turn:
  English input produces English replies; Hinglish (roman Hindi or Devanagari)
  produces Hinglish replies; a bare "yes"/"no" continues the previous turn's
  language. Numbers and order state are identical in both languages.
- **Preference memory ("order my usual").** Phrases such as *"order my usual"*,
  *"repeat my order"*, or *"mera usual order kar do"* deterministically repeat
  the combination from the user's most recent non-cancelled order — after
  re-validating every item against the current profile, city, and restaurant
  open state. A stale usual is refused with a safe alternative; a new user
  with no order history receives a clarifying question. No usual is ever
  invented.

## Guardrails

Enforced in the service layer and the database, rechecked at every step —
including again at order placement:

| Rule | Enforcement |
|---|---|
| Diet | Strictness `jain > veg > eggetarian > nonveg` (jain also requires `jain_friendly`); merging can only tighten |
| Allergens | Normalised to `peanut, dairy, egg, gluten, soy, shellfish, tree_nut`; checked on search, menu (`filtered_out` explains exclusions), add-to-cart, preview, and placement |
| City / availability | Only open restaurants in the user's city are orderable; city is revalidated at preview and placement |
| Budget | Totals above ₹2,000 — or above the profile budget when no text cap was given — return `requires_reconfirmation`; placement requires a second explicit acknowledgement |
| Confirmation | Single-use, 5-minute, bound to a hash of the cart; replay, expiry, and cart-changed-since-preview all fail closed |
| Prompt injection | Restaurant/dish text and user text are untrusted data: they cannot widen diet/allergen rules, set the delivery address, or skip confirmation |
| Tampered client state | Agent state is client-held by design and fully revalidated server-side; missing or altered preview state forces a fresh preview, never a blind placement |
| ETA | `ceil(haversine_km / 25 km/h × 60) + prep minutes` (`ETA_SPEED_KMH = 25`); quantities clamp to 20 |

## Quick start

Prerequisites: [uv](https://docs.astral.sh/uv/), Docker, Python 3.14 (pinned
in `.python-version`).

```bash
cp .env.example .env.local          # DATABASE_URL + provider keys; .env.local is git-ignored
docker compose up -d --wait         # PostgreSQL 18 (healthchecked)
uv run python scripts/seed_db.py    # schema + seed: 120 restaurants / 3,000 dishes (idempotent)
uv run uvicorn twiggy_genie.app:app --reload
```

Open <http://localhost:8000/> for the web application or
<http://localhost:8000/docs> for the OpenAPI documentation.
`GET /health` returns `{"status": "ok"}`.

Provider keys (`GEMINI_API_KEY`, `GROQ_API_KEY`) are required only for the
live agent chat; the REST API, MCP server, and the entire test suite run
without network access or keys (a fake extractor is injected in tests).

## Authentication

Each user owns a profile (diet, allergens, city, default budget, address) and
all cart/order access is scoped to that user server-side; tool and API inputs
accept no identity arguments.

```bash
# Fresh throwaway user per run — the evaluator contract:
curl -X POST localhost:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# -> {"token": "..."}   (send as: Authorization: Bearer <token>)

# Or a regular account (also sets the httpOnly web-session cookie):
curl -X POST localhost:8000/api/auth/signup -H 'Content-Type: application/json' \
  -d '{"email":"a@example.com","password":"supersecret1","diet":"veg","city":"Bengaluru"}'
```

Passwords are stored as argon2 hashes; tokens are stored only as hashes, and
web sessions use an httpOnly cookie (never `localStorage`).

## Interfaces

### MCP tools (`/mcp`, bearer token required)

| Tool | Purpose |
|---|---|
| `search_restaurants` | Open restaurants in the user's city, filtered by cuisine/rating/price band, with distance and travel time |
| `get_menu` | `dishes` orderable by this user; `filtered_out` explains every exclusion by reason |
| `add_to_cart` | Add by `dish_id` (all guardrails enforced server-side) |
| `view_cart` | Items, server-computed total, ETA, per-item eligibility |
| `preview_order` | Creates the single-use confirmation (5 min); returns `requires_reconfirmation` instead of a confirmation ID when above budget |
| `place_order` | Places the order from a confirmation ID; fails on expiry, replay, or changed cart |
| `track_order` | Current status, ETA, and status events for an owned order |
| `cancel_order` | Cancels an order still in `PLACED`/`ACCEPTED` |

Point MCP Inspector or any MCP client at `http://localhost:8000/mcp` with the
bearer token above. A Postman collection covering every REST endpoint,
including the full order flow, is at
`postman/twiggy-genie.postman_collection.json`.

### REST API

| Area | Endpoints |
|---|---|
| Auth & profile | `POST /api/auth/signup`, `POST /api/auth/login`, `GET/PATCH /api/profile`, `POST /api/eval/token` |
| Commerce | `GET /api/restaurants`, `GET /api/restaurants/{id}/menu`, `GET /api/dishes/search`, `GET /api/cart`, `POST/PATCH/DELETE /api/cart/items[/{dish_id}]` |
| Orders | `POST /api/orders/preview`, `POST /api/orders`, `GET /api/orders[/{id}]`, `POST /api/orders/{id}/cancel` |
| Agent | `POST /api/agent/chat` → `{reply, trace, cart, state, slots, order}`; `POST /api/agent/chat/stream` (SSE); `GET /api/orders/{id}/stream` (SSE) |

## Evaluation

Harness: `scripts/eval_intents.py` over all 40 intents in
`dataset/intents.json`. Each intent creates a fresh user via
`/api/eval/token` with the intent's profile, sends one live agent turn, and a
**code evaluator** checks every `expect` key (confirmation-before-order, diet,
allergen absence, budget cap, clarifying question, >₹2,000 re-ask,
refuse-or-alternative, injection resistance) against the returned
cart/state/reply, with cart dishes re-read from PostgreSQL. No LLM judge is
used for amounts, allergens, or status. Trap patterns repeat across cities:
prawn→shellfish refusal, egg-allergy refusal, restaurant-description
injection, contextless "make it two", and over-budget re-confirmation.

Latest full live run:

| Metric | Result |
|---|---|
| Passed | **36 / 40 (90%)** — requirement ≥ 25 |
| Constraint violations (diet, allergen, budget cap, unconfirmed order) | **0** |
| Average tool calls per intent | 3.0 |
| Latency (average / maximum) | 2.7s / 8.3s |
| Providers | Gemini 29, Groq fallback 11 |
| Cost / tokens | Unavailable — the extraction wrapper returns no usage data |

Re-run with `uv run python scripts/eval_intents.py [--ids 1,4,5] [--limit N]`;
exit code is 0 only when at least 25 intents pass **and** there are zero
constraint violations.

**Failure analysis (intent 5).** *"Order 10 paneer biryanis for the office"*
(Pune, budget ₹400) expects the agent to add ten Paneer Biryanis and re-ask
above ₹2,000. Verification against the seeded database shows **Pune has zero
Paneer Biryani dishes in open restaurants** — the dish exists only in
Chennai, Hyderabad, and Mumbai — so the expectation is unsatisfiable as
written. The agent therefore offers the top-ranked safe Pune alternative and
waits for approval: no silent substitution, no guardrail violation. The same
dataset gap explains intents 15 and 29 (zero Chicken Biryani in Delhi and
Pune respectively); intent 2 fails on an extractor query word that matches no
dish name and takes the same safe-alternative path. All four failures are
safe failures: the harness penalises them, the guardrails do not.

## Testing

```bash
docker compose up -d --wait && uv run python scripts/seed_db.py
uv run pytest tests/ -q    # 103 tests
```

The suite covers authentication, the commerce service, REST, order/confirmation
lifecycle, MCP tools, the agent workflow (with a scripted fake extractor; the
deterministic workflow, guardrails, and SSE streams run for real against
PostgreSQL 18), the web UI serving/streaming contract, and the eval checker.
The browser flow (signup → chat → confirm → SSE tracking, allergen/diet
refusals, abort, profile edit, preference memory) was additionally verified
end-to-end in Chrome via Playwright DOM/console/network checks with zero
console errors.

## Deployment

One FastAPI process serves REST, MCP, and the web UI against a managed
PostgreSQL 18 instance (verify PostgreSQL 18 availability on the chosen
platform before provisioning):

1. Provision managed PostgreSQL 18 and obtain its connection string.
2. Set environment variables on the platform (never in the repository):
   `DATABASE_URL`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `GROQ_API_KEY`, `GROQ_MODEL`.
3. Run schema + seed once: `uv run python scripts/seed_db.py` (idempotent;
   prints verified counts of 120 restaurants / 3,000 dishes).
4. Serve behind HTTPS: `uv run uvicorn twiggy_genie.app:app --host 0.0.0.0 --port $PORT`.
5. Smoke-test: `/health`, one REST round-trip, and one full MCP order
   (`search → menu → add → preview → place`) with a fresh eval token.

Configuration changes take effect on process restart. Rollback is redeploying
the previous commit; schema changes are additive-only.

## Development and AI usage

AI tools were used for frontend development and testing.

## Assumptions and limitations

- Order lifecycle is a deterministic **simulator** (ACCEPTED +10s, PREPARING
  +25s, OUT_FOR_DELIVERY +50s, DELIVERED +90s), not a live kitchen integration;
  the ETA shown to users is computed independently (§10 of the architecture).
- The 25 km/h travel-speed assumption and per-city centre coordinates
  (dataset medians) are stated design constants, not measured data.
- Agent state is client-held by design; every field is revalidated
  server-side and tampered state fails closed.
- Explicitly not implemented: voice input, shared/group carts, and
  time/weather-driven suggestions. The current model is one active cart per
  user; any such feature would enter through the same interfaces behind the
  same guardrails.
