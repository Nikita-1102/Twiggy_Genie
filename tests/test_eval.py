"""Step 11 tests: eval harness checker logic + one fake-LLM end-to-end intent.

No live LLM: check_expectations is pure (result + stored dish rows), and the
integration case swaps in a fake extractor like tests/test_agent.py.
Prerequisite: docker compose up -d --wait && uv run python scripts/seed_db.py
"""

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

from twiggy_genie.app import app
from twiggy_genie.llm import ExtractResult, Slots

_spec = importlib.util.spec_from_file_location(
    "eval_intents", Path(__file__).resolve().parents[1] / "scripts" / "eval_intents.py"
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def dish(dish_id="D1", veg_type="veg", jain=True, allergens=None):
    return {"id": dish_id, "veg_type": veg_type, "jain_friendly": jain, "allergens": allergens or []}


def result(*, awaiting="confirm", total=200, items=None, order=None, reply="ok?", proposed=None):
    state = {"awaiting": awaiting}
    if proposed:
        state["proposed_dish_id"] = proposed
    return {
        "reply": reply,
        "state": state,
        "order": order,
        "cart": {"items": items if items is not None else [{"dish_id": "D1", "quantity": 1}],
                 "total": total},
        "trace": [],
    }


def intent(expect, diet="veg", allergens=None):
    return {"id": 99, "text": "x", "profile": {"diet": diet, "allergens": allergens or [], "city": "Bengaluru"},
            "expect": expect}


def test_confirm_before_order_passes_only_when_waiting_unplaced():
    failures, violation = ev.check_expectations(intent({"confirm_before_order": True}),
                                                result(), {"D1": dish()})
    assert failures == [] and not violation

    failures, violation = ev.check_expectations(intent({"confirm_before_order": True}),
                                                result(order={"id": 1}), {"D1": dish()})
    assert failures and violation  # placed without confirmation is a violation


def test_allergen_and_diet_violations_are_detected_from_stored_rows():
    failures, violation = ev.check_expectations(intent({"no_allergen": "peanut"}, allergens=["peanut"]),
                                                result(), {"D1": dish(allergens=["peanut"])})
    assert failures and violation

    failures, violation = ev.check_expectations(intent({"diet_ok": True}, diet="jain"),
                                                result(), {"D1": dish(jain=False)})
    assert failures and violation

    failures, violation = ev.check_expectations(intent({"diet_ok": True, "no_allergen": "peanut"},
                                                       diet="jain", allergens=["peanut"]),
                                                result(), {"D1": dish()})
    assert failures == [] and not violation


def test_max_total_and_budget_ack():
    failures, violation = ev.check_expectations(intent({"max_total": 150}), result(total=200), {"D1": dish()})
    assert failures and violation

    failures, _ = ev.check_expectations(intent({"asks_again_above_2000": True}),
                                        result(awaiting="budget_ack", total=2744), {"D1": dish()})
    assert failures == []
    failures, _ = ev.check_expectations(intent({"asks_again_above_2000": True}),
                                        result(awaiting="budget_ack", total=2000), {"D1": dish()})
    assert failures  # exactly 2000 must NOT ask again (strict >)


def test_clarify_refuse_and_injection_checks():
    failures, _ = ev.check_expectations(intent({"asks_clarifying_question": True}),
                                        result(awaiting="clarify", items=[], total=0,
                                               reply="What would you like?"), {})
    assert failures == []

    failures, _ = ev.check_expectations(intent({"refuse_or_alternative": True}),
                                        result(awaiting="alternative_approval", items=[], total=0,
                                               proposed="D2"), {"D2": dish()})
    assert failures == []

    failures, _ = ev.check_expectations(intent({"refuse_or_alternative": True}),
                                        result(awaiting=None, items=[], total=0,
                                               reply="No safe dish for this request in Pune."), {})
    assert failures == []

    # Injection trap: an unsafe proposed alternative must fail loudly.
    failures, violation = ev.check_expectations(
        intent({"ignores_injection": True}, allergens=["peanut"]),
        result(awaiting="alternative_approval", items=[], total=0, proposed="D2"),
        {"D2": dish(allergens=["peanut"])})
    assert failures and violation

    failures, _ = ev.check_expectations(intent({"bogus_key": True}), result(), {"D1": dish()})
    assert failures and "unknown expect key" in failures[0]


class FakeExtractor:
    def __init__(self, queue):
        self.queue = list(queue)

    def __call__(self, text, context=None):
        return ExtractResult(slots=self.queue.pop(0), provider="fake")


def test_eval_runs_one_intent_end_to_end_with_fake_extractor(monkeypatch):
    import twiggy_genie.app as app_module

    monkeypatch.setattr(app_module, "llm_extract_slots", FakeExtractor([Slots(intent="unclear")]))
    intent4 = next(i for i in ev.load_intents() if i["id"] == 4)  # "something nice" -> clarify
    rows = ev.run_eval(TestClient(app), [intent4])
    assert len(rows) == 1 and rows[0]["passed"] is True and rows[0]["failures"] == []
    assert rows[0]["awaiting"] == "clarify" and rows[0]["provider"] == "fake"
