# Twiggy Genie

Order food from any AI assistant, over MCP. A user says *"order something spicy
under ₹300 that arrives in 30 minutes, no peanuts, I'm vegetarian"* — and the
order is placed safely: allergen, diet, budget, and confirmation rules are
enforced in code, not just in a prompt.

**Status:** in development, built step by step (Steps 1–2 of 12 done).
Full design, diagrams, and build order: [`ARCHITECTURE.md`](./ARCHITECTURE.md).

## Run locally (current state)

```bash
docker compose up -d --wait          # PostgreSQL 18
uv run python scripts/smoke_db.py    # expect: SMOKE PASS
docker compose down
```

The complete README — including how to get a test token
(`POST /api/eval/token`) for the MCP server — arrives at Step 12.
