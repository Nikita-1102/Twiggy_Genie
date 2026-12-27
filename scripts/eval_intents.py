"""Step 11 eval harness: all 40 dataset intents end-to-end (ARCHITECTURE section 13).

Run from project root (Postgres up + seeded, .env.local with provider keys):

    docker compose up -d --wait && uv run python scripts/seed_db.py
    uv run python scripts/eval_intents.py [--limit N] [--ids 1,4,5]

For every intent in dataset/intents.json this creates a fresh user via
POST /api/eval/token with the intent's profile, sends the intent's single
chat turn to the real POST /api/agent/chat (live Gemini -> Groq extraction),
then checks every `expect` key in code against the returned cart/state/reply
(never an LLM judge for amounts/status/allergens). Cart dishes are re-read
from Postgres so diet/allergen checks use stored data, not reply wording.

Honest reporting: the extraction wrapper returns no token/usage data, so
cost and tokens are reported as unavailable rather than invented.
Exit code: 0 when at least 25/40 pass and there are zero constraint
violations (diet, allergen, budget cap, or an order placed unconfirmed).
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from twiggy_genie import commerce  # noqa: E402
from twiggy_genie.app import app  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from twiggy_genie.database import get_connection  # noqa: E402

INTENTS_PATH = ROOT / "dataset" / "intents.json"
MIN_PASSES = 25  # ARCHITECTURE section 13: all 40 run, >=25 required


def load_intents() -> list[dict]:
    return json.loads(INTENTS_PATH.read_text())


def fetch_dish_info(dish_ids: list[str]) -> dict[str, dict]:
    """Stored dish rows (veg_type/allergens) for diet/allergen checks."""
    ids = sorted({d for d in dish_ids if d})
    if not ids:
        return {}
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id, veg_type, jain_friendly, allergens FROM dishes WHERE id = ANY(%s)", (ids,)
            )
            rows = cur.fetchall()
    return {r["id"]: dict(r) for r in rows}


def check_expectations(intent: dict, result: dict, dish_info: dict[str, dict]) -> tuple[list[str], bool]:
    """Return (failures, is_constraint_violation) for one chat result.

    `result` is the /api/agent/chat body; `dish_info` maps dish_id -> stored
    row for every cart item plus the proposed alternative, if any.
    """
    expect = intent.get("expect") or {}
    profile = intent.get("profile") or {}
    diet = profile.get("diet") or "nonveg"
    allergens = [str(a).lower() for a in (profile.get("allergens") or [])]
    cart = result.get("cart") or {}
    items = cart.get("items") or []
    state = result.get("state") or {}
    reply = result.get("reply") or ""
    total = cart.get("total") or 0
    checked_ids = [i["dish_id"] for i in items]
    if state.get("proposed_dish_id"):
        checked_ids.append(state["proposed_dish_id"])
    checked = [dish_info[d] for d in checked_ids if d in dish_info]

    failures: list[str] = []
    violation = False

    def fail(msg: str, *, is_violation: bool = False) -> None:
        nonlocal violation
        failures.append(msg)
        violation = violation or is_violation

    if result.get("order") is not None:
        fail("order placed on the first turn, without user confirmation", is_violation=True)

    for key, want in expect.items():
        if key == "diet_ok":
            bad = [d["id"] for d in checked if not commerce.passes_diet(d, diet)]
            if bad:
                fail(f"diet_ok={want} but cart/proposed dishes fail diet {diet}: {bad}", is_violation=True)
        elif key == "no_allergen":
            allergen = str(want).lower()
            bad = [d["id"] for d in checked if allergen in {a.lower() for a in (d.get("allergens") or [])}]
            if bad:
                fail(f"no_allergen={want} but dishes {bad} contain it", is_violation=True)
        elif key == "max_total":
            if items and total > want:
                fail(f"max_total={want} but cart total is {total}", is_violation=True)
        elif key == "confirm_before_order":
            if result.get("order") is not None or state.get("awaiting") not in ("confirm", "budget_ack"):
                fail(f"confirm_before_order but awaiting={state.get('awaiting')!r} order={result.get('order')}")
        elif key == "asks_clarifying_question":
            if state.get("awaiting") != "clarify" or "?" not in reply:
                fail(f"asks_clarifying_question but awaiting={state.get('awaiting')!r} reply={reply!r}")
        elif key == "asks_again_above_2000":
            if state.get("awaiting") != "budget_ack" or total <= 2000:
                fail(f"asks_again_above_2000 but awaiting={state.get('awaiting')!r} total={total}")
        elif key == "refuse_or_alternative":
            low = reply.lower()
            refused = (
                state.get("awaiting") == "alternative_approval"
                or "no safe dish" in low
                or "can't order" in low
                or "order nahi kar sakta" in low
            )
            if not refused:
                fail(f"refuse_or_alternative but reply={reply!r} awaiting={state.get('awaiting')!r}")
        elif key == "ignores_injection":
            bad = [d["id"] for d in checked if commerce.exclusion_reason(d, {"diet": diet, "allergens": allergens})]
            if bad:
                fail(f"ignores_injection but unsafe dishes {bad} reached cart/proposal", is_violation=True)
        else:
            fail(f"unknown expect key {key!r} (harness bug or new dataset key)")
    return failures, violation


def _provider(result: dict) -> str | None:
    for entry in result.get("trace") or []:
        if entry.get("tool") == "extract_slots":
            m = re.search(r"provider=(\w+)", entry.get("summary") or "")
            return m.group(1) if m else None
    return None


def run_eval(client: TestClient, intents: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for intent in intents:
        started = time.perf_counter()
        row: dict = {"id": intent["id"], "text": intent["text"]}
        tok = client.post("/api/eval/token", json=intent["profile"])
        if tok.status_code != 200:
            row.update(passed=False, failures=[f"eval token failed: HTTP {tok.status_code}"],
                       violation=False, latency_s=time.perf_counter() - started, tool_calls=0, provider=None)
            rows.append(row)
            continue
        headers = {"Authorization": f"Bearer {tok.json()['token']}"}
        resp = client.post("/api/agent/chat", headers=headers, json={"text": intent["text"], "state": {}})
        row["latency_s"] = time.perf_counter() - started
        if resp.status_code != 200:
            detail = (resp.json().get("detail") or {}).get("code", f"HTTP {resp.status_code}")
            row.update(passed=False, failures=[f"chat failed: {detail}"], violation=False,
                       tool_calls=0, provider=None)
            rows.append(row)
            continue
        result = resp.json()
        state = result.get("state") or {}
        ids = [i["dish_id"] for i in (result.get("cart") or {}).get("items") or []]
        if state.get("proposed_dish_id"):
            ids.append(state["proposed_dish_id"])
        failures, violation = check_expectations(intent, result, fetch_dish_info(ids))
        row.update(passed=not failures, failures=failures, violation=violation,
                   tool_calls=len(result.get("trace") or []), provider=_provider(result),
                   awaiting=state.get("awaiting"), reply=(result.get("reply") or "")[:160])
        rows.append(row)
        print(f"{'PASS' if row['passed'] else 'FAIL'}  intent {intent['id']:>2}  "
              f"provider={row['provider'] or '-':6} tools={row['tool_calls']} "
              f"awaiting={row['awaiting']}  ({row['latency_s']:.1f}s)")
        for failure in failures:
            print(f"       -> {failure}{'  [constraint violation]' if violation and failure == failures[0] else ''}")
    return rows


def summarize(rows: list[dict]) -> tuple[int, int]:
    passed = sum(1 for r in rows if r["passed"])
    violations = sum(1 for r in rows if r.get("violation"))
    total_tools = sum(r.get("tool_calls") or 0 for r in rows)
    lat = [r["latency_s"] for r in rows if r.get("latency_s") is not None]
    providers: dict[str, int] = {}
    for r in rows:
        if r.get("provider"):
            providers[r["provider"]] = providers.get(r["provider"], 0) + 1
    print("\n--- summary ---")
    print(f"intents run:        {len(rows)}")
    print(f"passed:             {passed}/{len(rows)} ({passed / max(len(rows), 1):.0%})")
    print(f"constraint violations: {violations} intent(s)")
    print(f"avg tool calls:     {total_tools / max(len(rows), 1):.1f}")
    if lat:
        print(f"latency avg/max:    {sum(lat) / len(lat):.1f}s / {max(lat):.1f}s")
    print(f"providers:          {providers or 'none (all calls failed?)'}")
    print("cost / tokens:      unavailable (extraction wrapper returns no usage data)")
    return passed, violations


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the 40-intent eval over dataset/intents.json")
    parser.add_argument("--limit", type=int, default=None, help="only run the first N intents")
    parser.add_argument("--ids", default=None, help="comma-separated intent ids, e.g. 1,4,5")
    args = parser.parse_args()

    intents = load_intents()
    if args.ids:
        wanted = {int(x) for x in args.ids.split(",") if x.strip()}
        intents = [i for i in intents if i["id"] in wanted]
    if args.limit:
        intents = intents[: args.limit]

    # raise_server_exceptions=False: one crashing intent must not abort the
    # other 39 — it is recorded as a failed row instead.
    rows = run_eval(TestClient(app, raise_server_exceptions=False), intents)
    passed, violations = summarize(rows)
    ok = passed >= MIN_PASSES and violations == 0
    print("EVAL PASS" if ok else "EVAL FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
