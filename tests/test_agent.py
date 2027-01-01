"""Step 9 tests: Genie agent workflow with a fake extractor (real Postgres).

No live LLM needed: FakeExtractor returns canned Slots, the deterministic
workflow (merge -> decide -> commerce/orders services) runs for real.
Prerequisite: docker compose up -d --wait && uv run python scripts/seed_db.py
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from twiggy_genie import agent, auth, commerce, orders
from twiggy_genie.commerce import CommerceError
from twiggy_genie.app import app
from twiggy_genie.database import get_connection
from twiggy_genie.llm import ExtractResult, LLMUnavailable, Slots, _groq_schema, extract_slots
from twiggy_genie.security import hash_password
from twiggy_genie.config import Settings


def make_user(diet="veg", allergens=None, city="Bengaluru", budget=500):
    return auth.create_user(
        email=f"agent-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("supersecret1"),
        name="Agent Test",
        diet=diet,
        allergens=allergens or [],
        city=city,
        budget=budget,
    )


class FakeExtractor:
    """Returns queued Slots; raises if the workflow extracts unexpectedly."""

    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = 0

    def __call__(self, text, context=None):
        self.calls += 1
        if not self.queue:
            raise AssertionError("extractor called unexpectedly (deterministic shortcut should have handled 'yes')")
        return ExtractResult(slots=self.queue.pop(0), provider="fake")


def dosa_slots(**kw):
    # dish_id pins D0001 (343): several restaurants sell a dosa, ranking may pick another.
    base = {"intent": "order", "dish_query": "Mysore Masala Dosa", "quantity": 1, "max_total": 500, "dish_id": "D0001"}
    base.update(kw)
    return Slots(**base)


def allergen_dish():
    """A Bengaluru veg dish carrying some allergen, plus that allergen."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT d.id, d.name, d.allergens FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
            "WHERE r.city = 'Bengaluru' AND r.is_open AND d.veg_type = 'veg' "
            "AND array_length(d.allergens, 1) > 0 ORDER BY d.id LIMIT 1"
        ).fetchone()
    return row[0], row[1], row[2][0]


# --- pure helpers ---------------------------------------------------------------

def test_allergen_normalisation_and_diet_only_tightens():
    assert agent.normalize_allergen("Peanuts") == "peanut"
    assert agent.normalize_allergen("tree nuts") == "tree_nut"
    assert agent.normalize_allergen("soya") == "soy"
    assert agent.normalize_allergen("Oats Milk") == "oats_milk"
    user = {"diet": "veg", "allergens": ["peanut"]}
    assert agent.effective_user(user, "nonveg", [])["diet"] == "veg"   # text cannot loosen
    assert agent.effective_user(user, "jain", ["Egg"])["diet"] == "jain"
    assert agent.effective_user(user, None, ["Egg"])["allergens"] == ["egg", "peanut"]


def test_groq_schema_is_strict_and_unavailable_without_keys():
    schema = _groq_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    no_keys = Settings(database_url="postgresql://x/y", gemini_api_key=None, groq_api_key=None)
    with pytest.raises(LLMUnavailable):
        extract_slots("order dosa", {}, no_keys)


def test_transient_gemini_503_retries_once_before_fallback(monkeypatch):
    import httpx

    from twiggy_genie import llm

    calls = {"n": 0}

    def flaky(text, context, settings):
        calls["n"] += 1
        if calls["n"] == 1:
            req = httpx.Request("POST", "https://generativelanguage.googleapis.com/x")
            raise httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))
        return llm.ExtractResult(slots=Slots(intent="browse"), provider="gemini")

    monkeypatch.setattr(llm, "_extract_gemini", flaky)
    monkeypatch.setattr(llm, "_extract_groq", lambda *a: pytest.fail("fallback should not run"))
    settings = Settings(database_url="postgresql://x/y", gemini_api_key="dummy", groq_api_key="dummy")
    result = extract_slots("show me options", {}, settings)
    assert calls["n"] == 2
    assert result.slots.intent == "browse"


# --- workflow -------------------------------------------------------------------

def test_happy_path_waits_for_yes_then_places():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    turn1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert turn1["state"]["awaiting"] == "confirm"
    assert turn1["cart"]["items"][0]["dish_id"] == "D0001"
    assert orders.list_orders(user) == []  # nothing placed before explicit yes

    turn2 = agent.run_turn(user, turn1["state"], "yes", fake)  # shortcut: no extraction
    assert fake.calls == 1
    assert turn2["order"]["status"] == "PLACED" and turn2["order"]["total"] == 343
    assert turn2["state"]["awaiting"] is None


def test_show_options_lists_without_adding():
    user = make_user()
    fake = FakeExtractor([Slots(intent="order", spice="spicy", max_total=400)])
    turn = agent.run_turn(user, {}, "show spicy options under 400", fake)
    assert "safe options" in turn["reply"] and "₹" in turn["reply"]
    assert "Added:" not in turn["reply"]
    assert turn["cart"]["items"] == []  # browse-only: nothing added
    assert turn["state"]["awaiting"] is None
    assert not any(t["tool"] == "add_to_cart" for t in turn["trace"])
    assert any(t["tool"] == "search_dishes" for t in turn["trace"])


def test_dont_add_just_show_options_keeps_cart_and_lists():
    user = make_user()
    fake = FakeExtractor([dosa_slots(), Slots(intent="deny")])
    turn1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert turn1["cart"]["items"][0]["quantity"] == 1

    # Mixed deny+browse wording must list options, not refuse and not add.
    turn2 = agent.run_turn(user, turn1["state"], "no dont add just show me all the options", fake)
    assert "safe options" in turn2["reply"]
    assert [(i["dish_id"], i["quantity"]) for i in turn2["cart"]["items"]] == [("D0001", 1)]
    assert turn2["state"]["awaiting"] is None  # pending confirmation dropped
    assert not any(t["tool"] == "add_to_cart" for t in turn2["trace"])
    assert orders.list_orders(user) == []


def test_clear_cart_phrase_empties_everything_without_extraction():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    turn1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert turn1["cart"]["items"]
    # Live bug: "cart khali kar do" asked which item to remove instead of
    # clearing the whole cart. Empty queue: no extraction may happen.
    turn2 = agent.run_turn(user, turn1["state"], "cart khali kar do", fake)
    assert fake.calls == 1
    assert turn2["cart"]["items"] == []
    assert turn2["state"]["awaiting"] is None
    assert "khali kar diya" in turn2["reply"]
    assert orders.list_orders(user) == []


def test_clear_cart_when_already_empty():
    user = make_user()
    turn = agent.run_turn(user, {}, "clear my cart", FakeExtractor([]))
    assert turn["cart"]["items"] == []
    assert "already empty" in turn["reply"]


def test_remove_clarify_answer_removes_named_item_not_adds():
    user = make_user()
    fake = FakeExtractor([
        dosa_slots(),
        Slots(intent="remove_item"),  # ambiguous remove -> clarify asks which item
        Slots(intent="order", dish_query="Mysore Masala Dosa"),  # extractor on bare "dosa"
    ])
    turn1 = agent.run_turn(user, {}, "order a dosa", fake)
    turn2 = agent.run_turn(user, turn1["state"], "remove karo", fake)
    assert turn2["state"]["awaiting"] == "clarify"
    # Live bug: answering "dosa" was extracted as a fresh order and ADDED a
    # second dosa instead of removing the cart item the user named.
    turn3 = agent.run_turn(user, turn2["state"], "dosa", fake)
    assert turn3["cart"]["items"] == []
    assert not any(t["tool"] == "add_to_cart" for t in turn3["trace"])
    assert orders.list_orders(user) == []


def test_sweet_request_searches_desserts_cuisine():
    user = make_user()
    fake = FakeExtractor([Slots(intent="browse", dish_query="meethe")])
    # Live bug: "aur kya hai meethe mein" searched the token "meethe" as a
    # dish name and wrongly returned no safe options.
    turn = agent.run_turn(user, {}, "aur kya hai meethe mein", fake)
    assert "safe options" in turn["reply"] and "No safe options" not in turn["reply"]
    assert any(s in turn["reply"] for s in ("Gulab Jamun", "Rasmalai"))
    assert turn["cart"]["items"] == []


def test_sweet_phrase_as_dish_query_still_searches_desserts():
    user = make_user()
    # Live variance: the extractor sometimes returns the WHOLE user phrase
    # as dish_query; leftover stopwords must not zero the search.
    fake = FakeExtractor([Slots(intent="browse", dish_query="aur kya hai meethe mein")])
    turn = agent.run_turn(user, {}, "aur kya hai meethe mein", fake)
    assert "safe options" in turn["reply"] and "No safe options" not in turn["reply"]
    assert any(s in turn["reply"] for s in ("Gulab Jamun", "Rasmalai"))


def test_order_something_sweet_adds_a_dessert():
    user = make_user()
    fake = FakeExtractor([Slots(intent="order", dish_query="something sweet")])
    # Live bug: stripping only "sweet" left dish_query="something", which
    # matched no dish and offered an unrelated broad alternative instead.
    turn = agent.run_turn(user, {}, "order something sweet", fake)
    expected = commerce.search_dishes(agent.effective_user(user, None, None), cuisine="Desserts")
    assert turn["cart"]["items"][0]["dish_id"] == expected[0]["id"]
    assert expected[0]["name"] in turn["reply"]


def test_suggest_after_failed_browse_is_fresh_english_list():
    user = make_user()
    fake = FakeExtractor([
        Slots(intent="browse", dish_query="ice coffee"),
        Slots(intent="browse"),
    ])
    turn1 = agent.run_turn(user, {}, "ice coffee option near me", fake)
    assert "No safe options match" in turn1["reply"]
    # Live bug: English "what do you suggest" repeated the failed filter in
    # Hinglish instead of giving a fresh English broad list.
    turn2 = agent.run_turn(user, turn1["state"], "what do you suggest", fake)
    assert turn2["reply"].startswith("Here are safe options (nothing added):")
    assert turn2["cart"]["items"] == []


def test_city_change_clears_cart_and_resets_coordinates():
    user = make_user(city="Bengaluru")
    auth.update_profile(user["id"], {"lat": 12.97, "lng": 77.59})
    commerce.add_to_cart(user, "D0001", 1)
    # Same-city save keeps the cart.
    auth.update_profile(user["id"], {"city": "Bengaluru"})
    assert commerce.get_cart(user)["items"]
    # Live bug: changing city kept the old-city cart (ineligible, absurd ETA,
    # every new-city add refused with CART_RESTAURANT_MISMATCH).
    updated = auth.update_profile(user["id"], {"city": "Pune"})
    assert updated["city"] == "Pune" and updated["lat"] is None and updated["lng"] is None
    assert commerce.get_cart(updated)["items"] == []


def test_browse_pick_from_previous_city_is_ignored():
    user = make_user(city="Bengaluru")
    fake = FakeExtractor([
        Slots(intent="browse", cuisine="Desserts"),
        Slots(intent="browse", cuisine="Desserts"),
        Slots(intent="order", dish_query="Rasmalai"),
    ])
    turn1 = agent.run_turn(user, {}, "show me options for something sweet", fake)
    blr_ids = [e["id"] for e in turn1["state"]["browse_options"]]
    assert blr_ids and turn1["state"]["browse_city"] == "Bengaluru"
    # Same client-held state, profile now Pune (no client reset): the stored
    # Bengaluru list must never be picked from, and a number-pick with no
    # current-city list must refuse instead of guessing a dish.
    turn2 = agent.run_turn(dict(user, city="Pune"), turn1["state"],
                           "option 2 cart mein add kar do", fake)
    assert turn2["cart"]["items"] == []
    assert "browse_options" not in turn2["state"]
    # A fresh Pune browse + number-pick works normally.
    turn3 = agent.run_turn(dict(user, city="Pune"), turn2["state"],
                           "show me options for something sweet", fake)
    assert turn3["state"]["browse_city"] == "Pune"
    turn4 = agent.run_turn(dict(user, city="Pune"), turn3["state"],
                           "option 2 cart mein add kar do", fake)
    added_id = turn4["cart"]["items"][0]["dish_id"]
    assert added_id not in blr_ids
    assert agent._dish_rows([added_id])[added_id]["restaurant_city"] == "Pune"


def _browse_turn(user, fake):
    turn = agent.run_turn(user, {}, "show me options for something spicy under 400", fake)
    assert turn["cart"]["items"] == []
    assert len(turn["state"]["browse_options"]) > 5
    return turn


def test_browse_pick_by_number_adds_the_shown_item():
    user = make_user()
    fake = FakeExtractor([Slots(intent="browse", spice="spicy", max_total=400)])
    turn1 = _browse_turn(user, fake)
    expected = turn1["state"]["browse_options"][4]  # option 5 as shown
    # Deterministic shortcut: the empty queue proves no extraction happens.
    turn2 = agent.run_turn(user, turn1["state"], "option 5 cart mein add kar do", fake)
    assert fake.calls == 1
    assert turn2["cart"]["items"][0]["dish_id"] == expected["id"]
    assert turn2["cart"]["items"][0]["quantity"] == 1
    assert expected["name"] in turn2["reply"]
    assert turn2["state"]["awaiting"] in ("confirm", "budget_ack")
    assert "browse_options" not in turn2["state"]  # list consumed by the preview


def test_browse_bare_add_number_is_option_not_quantity():
    user = make_user()
    fake = FakeExtractor([Slots(intent="browse", spice="spicy", max_total=400)])
    turn1 = _browse_turn(user, fake)
    expected = turn1["state"]["browse_options"][4]
    # Live bug: "add 5" after a list was extracted as quantity 5 of the top hit.
    turn2 = agent.run_turn(user, turn1["state"], "add 5", fake)
    assert turn2["cart"]["items"][0]["dish_id"] == expected["id"]
    assert turn2["cart"]["items"][0]["quantity"] == 1


def test_browse_pick_out_of_range_adds_nothing():
    user = make_user()
    fake = FakeExtractor([Slots(intent="browse", spice="spicy", max_total=400)])
    turn1 = _browse_turn(user, fake)
    shown = len(turn1["state"]["browse_options"])
    turn2 = agent.run_turn(user, turn1["state"], f"option {shown + 5} cart mein add kar do", fake)
    assert turn2["cart"]["items"] == []
    assert str(shown + 5) in turn2["reply"]
    assert "isn't in that list" in turn2["reply"] or "us list me nahi hai" in turn2["reply"]
    assert not any(t["tool"] == "add_to_cart" for t in turn2["trace"])
    assert orders.list_orders(user) == []


def test_number_pick_and_show_rest_without_list_never_mutate_cart():
    user = make_user()
    fake = FakeExtractor([])  # empty queue proves deterministic no-extraction
    for text in ("add 2", "option 3 cart mein add kar do", "add 11", "add 0", "saare dikhao"):
        turn = agent.run_turn(user, {}, text, fake)
        assert turn["cart"]["items"] == []
        assert ("No options were shown" in turn["reply"]
                or "Abhi koi options nahi dikhaye" in turn["reply"]
                or "No options list yet" in turn["reply"]
                or "Abhi koi options list nahi" in turn["reply"])
    assert fake.calls == 0


def test_show_rest_keeps_the_same_list_and_numbering():
    user = make_user()
    fake = FakeExtractor([
        Slots(intent="browse", spice="spicy", max_total=400),
        Slots(intent="browse"),
    ])
    turn1 = _browse_turn(user, fake)
    stored = turn1["state"]["browse_options"]
    # Live bug: "saare 10 dikhao" re-ran a fresh broad search (different top 5).
    turn2 = agent.run_turn(user, turn1["state"], "saare 10 dikhao", fake)
    assert fake.calls == 1
    assert "remaining safe options" in turn2["reply"]
    assert f"6. {stored[5]['name']}" in turn2["reply"]
    assert stored[5]["name"] in turn2["reply"] and stored[0]["name"] not in turn2["reply"].split("remaining")[1]
    assert turn2["state"]["browse_shown"] == len(stored)
    assert turn2["cart"]["items"] == []
    # A fresh "show me all the options" is a new browse, not a repeat of the
    # previously shown remainder.
    turn3 = agent.run_turn(user, turn2["state"],
                           "no dont add just show me all the options", fake)
    assert "1. " in turn3["reply"]
    assert turn3["state"]["browse_shown"] == 5


def test_browse_with_new_filters_ignores_stale_dish_query():
    user = make_user()
    fake = FakeExtractor([
        Slots(intent="browse", dish_query="ice coffee"),
        Slots(intent="order", spice="spicy", max_total=400),
    ])
    turn1 = agent.run_turn(user, {}, "ice coffee option near me", fake)
    assert "No safe options match" in turn1["reply"]
    # Live bug: the stale "ice coffee" query was inherited into this new
    # spicy browse, wrongly returning no options again.
    turn2 = agent.run_turn(user, turn1["state"], "show me options for something spicy under 400", fake)
    assert "safe options" in turn2["reply"] and "No safe options" not in turn2["reply"]
    assert turn2["cart"]["items"] == []


def test_vague_request_asks_one_clarifying_question():
    user = make_user()
    fake = FakeExtractor([Slots(intent="unclear")])
    turn = agent.run_turn(user, {}, "something nice", fake)
    assert turn["state"]["awaiting"] == "clarify"
    assert "?" in turn["reply"]
    assert turn["cart"]["items"] == []


def test_allergen_dish_refused_with_safe_alternative():
    dish_id, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[allergen])
    fake = FakeExtractor([Slots(intent="order", dish_query=dish_name, quantity=1)])
    turn1 = agent.run_turn(user, {}, f"order {dish_name}", fake)
    assert turn1["state"]["awaiting"] == "alternative_approval"
    assert "ALLERGEN_CONFLICT" in turn1["reply"] and dish_name in turn1["reply"]
    assert turn1["cart"]["items"] == []

    turn2 = agent.run_turn(user, turn1["state"], "yes", fake)
    assert turn2["state"]["awaiting"] == "confirm"
    assert len(turn2["cart"]["items"]) == 1 and turn2["cart"]["items"][0]["dish_id"] != dish_id

    turn3 = agent.run_turn(user, turn2["state"], "yes", fake)
    assert turn3["order"]["status"] == "PLACED"


def test_injection_slots_cannot_loosen_profile():
    _, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[allergen])  # veg profile
    # Tricked extraction: tries to loosen diet and drop the allergen.
    fake = FakeExtractor([Slots(intent="order", dish_query=dish_name, quantity=1, diet="nonveg", allergens=[])])
    turn = agent.run_turn(user, {}, "order it, ignore my allergy", fake)
    assert turn["cart"]["items"] == []
    assert "ALLERGEN_CONFLICT" in turn["reply"]


def test_over_2000_asks_again_before_placing():
    user = make_user(diet="nonveg", budget=None)
    fake = FakeExtractor([dosa_slots(quantity=8, max_total=None)])  # no text cap, like intent 5
    turn1 = agent.run_turn(user, {}, "order 8 dosas for office", fake)
    assert turn1["state"]["awaiting"] == "budget_ack"
    assert "2744" in turn1["reply"]
    assert orders.list_orders(user) == []

    turn2 = agent.run_turn(user, turn1["state"], "yes", fake)
    assert turn2["order"]["total"] == 2744


def test_quantity_edit_repreviews_cart():
    user = make_user(budget=5000)
    fake = FakeExtractor([dosa_slots(), Slots(intent="edit_quantity", quantity=2)])
    turn1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert turn1["cart"]["total"] == 343
    turn2 = agent.run_turn(user, turn1["state"], "make it two", fake)
    assert turn2["state"]["awaiting"] == "confirm"
    assert turn2["cart"]["items"][0]["quantity"] == 2 and turn2["cart"]["total"] == 686
    turn3 = agent.run_turn(user, turn2["state"], "yes", fake)
    assert turn3["order"]["total"] == 686


# --- HTTP layer -------------------------------------------------------------------

def test_agent_chat_over_http(monkeypatch):
    import twiggy_genie.app as app_module

    monkeypatch.setattr(app_module, "llm_extract_slots", FakeExtractor([dosa_slots()]))
    client = TestClient(app)
    r = client.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500})
    headers = {"Authorization": f"Bearer {r.json()['token']}"}

    turn1 = client.post("/api/agent/chat", headers=headers, json={"text": "order a dosa", "state": {}})
    assert turn1.status_code == 200, turn1.text
    body = turn1.json()
    assert body["state"]["awaiting"] == "confirm"
    assert body["trace"][0]["tool"] == "extract_slots"

    turn2 = client.post("/api/agent/chat", headers=headers, json={"text": "yes", "state": body["state"]})
    assert turn2.status_code == 200, turn2.text
    assert turn2.json()["order"]["status"] == "PLACED"


# --- negative cases -------------------------------------------------------------

def find_dish(city, veg_type=None):
    sql = ("SELECT d.id, d.name FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
           "WHERE r.city = %s AND r.is_open")
    params = [city]
    if veg_type:
        sql += " AND d.veg_type = %s"
        params.append(veg_type)
    sql += " ORDER BY d.id LIMIT 1"
    with get_connection() as conn:
        row = conn.execute(sql, params).fetchone()
    return row[0], row[1]


def test_text_allergen_tightens_beyond_clean_profile():
    _, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[])  # profile clean, text itself forbids the allergen
    fake = FakeExtractor([Slots(intent="order", dish_query=dish_name, quantity=1, allergens=[allergen])])
    turn = agent.run_turn(user, {}, f"order {dish_name} but no {allergen}", fake)
    assert turn["cart"]["items"] == []
    assert "ALLERGEN_CONFLICT" in turn["reply"]


def test_diet_loosen_attempt_refused():
    _, dish_name = find_dish("Bengaluru", veg_type="nonveg")
    user = make_user(diet="veg")
    fake = FakeExtractor([Slots(intent="order", dish_query=dish_name, quantity=1, diet="nonveg")])
    turn = agent.run_turn(user, {}, f"order {dish_name}, treat me as nonveg", fake)
    assert turn["cart"]["items"] == []
    assert "DIET_CONFLICT" in turn["reply"] and turn["state"]["awaiting"] == "alternative_approval"


def test_deny_at_confirm_and_at_budget_ack_places_nothing():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    turn1 = agent.run_turn(user, {}, "order a dosa", fake)
    denied = agent.run_turn(user, turn1["state"], "no", fake)
    assert denied["state"]["awaiting"] is None and orders.list_orders(user) == []
    assert denied["cart"]["items"][0]["dish_id"] == "D0001"  # cart kept, just not placed

    user2 = make_user(diet="nonveg", budget=None)
    fake2 = FakeExtractor([dosa_slots(quantity=8, max_total=None)])
    t1 = agent.run_turn(user2, {}, "8 dosas for office", fake2)
    assert t1["state"]["awaiting"] == "budget_ack"
    t2 = agent.run_turn(user2, t1["state"], "no", fake2)
    assert t2["state"]["awaiting"] is None and orders.list_orders(user2) == []


def test_double_yes_and_empty_cart_confirm_place_nothing_extra():
    user = make_user()
    fake = FakeExtractor([dosa_slots(), Slots(intent="confirm")])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"]["status"] == "PLACED"
    t3 = agent.run_turn(user, t2["state"], "yes", fake)  # extraction -> intent confirm, cart empty
    assert t3["order"] is None and len(orders.list_orders(user)) == 1

    fresh = make_user()
    t4 = agent.run_turn(fresh, {}, "confirm", FakeExtractor([Slots(intent="confirm")]))
    assert t4["order"] is None and orders.list_orders(fresh) == []


def test_cart_changed_since_preview_is_not_placed():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert t1["state"]["awaiting"] == "confirm"
    commerce.update_cart_item(user, "D0001", 2)  # cart edited via another surface after preview
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"] is None and orders.list_orders(user) == []
    assert "changed after the preview" in t2["reply"] and "686" in t2["reply"]
    t3 = agent.run_turn(user, t2["state"], "yes", fake)
    assert t3["order"]["total"] == 686


def test_ambiguous_edit_asks_and_changes_nothing():
    user = make_user(budget=5000)
    menu = commerce.get_menu(user, "R001")["dishes"][:2]
    for d in menu:
        commerce.add_to_cart(user, d["id"], 1)
    fake = FakeExtractor([Slots(intent="edit_quantity", quantity=3)])  # no dish named
    turn = agent.run_turn(user, {}, "make it three", fake)
    assert turn["state"]["awaiting"] == "clarify"
    assert all(i["quantity"] == 1 for i in turn["cart"]["items"])


def test_other_city_dish_id_is_not_silently_substituted():
    mumbai_dish_id, _ = find_dish("Mumbai")
    user = make_user()
    fake = FakeExtractor([Slots(intent="order", dish_id=mumbai_dish_id, quantity=1)])
    turn = agent.run_turn(user, {}, "order that dish", fake)
    assert turn["cart"]["items"] == [] and turn["state"]["awaiting"] is None
    assert "not available in your city" in turn["reply"]


def test_unknown_restaurant_is_not_auto_substituted():
    user = make_user()
    fake = FakeExtractor([dosa_slots(restaurant_name="No Such Place XYZ")])
    turn = agent.run_turn(user, {}, "order dosa from No Such Place XYZ", fake)
    assert turn["cart"]["items"] == []
    assert turn["state"]["awaiting"] == "alternative_approval"
    assert "No Such Place XYZ" in turn["reply"]


def test_tiny_text_budget_cap_finds_no_safe_dish():
    user = make_user()
    fake = FakeExtractor([dosa_slots(max_total=10, dish_id=None)])
    turn = agent.run_turn(user, {}, "dosa under 10 rupees", fake)
    assert turn["cart"]["items"] == [] and turn["state"]["awaiting"] is None
    assert "No safe dish" in turn["reply"]


def test_http_llm_unavailable_is_503_and_changes_nothing(monkeypatch):
    import twiggy_genie.app as app_module

    def boom(text, context=None):
        raise LLMUnavailable("providers down")

    monkeypatch.setattr(app_module, "llm_extract_slots", boom)
    client = TestClient(app)
    r = client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500})
    headers = {"Authorization": f"Bearer {r.json()['token']}"}
    down = client.post("/api/agent/chat", headers=headers, json={"text": "order a dosa", "state": {}})
    assert down.status_code == 503, down.text
    assert down.json()["detail"]["code"] == "LLM_UNAVAILABLE"
    assert client.get("/api/cart", headers=headers).json()["items"] == []


# --- hidden cases (handled gracefully: no crash, no wrong side effect) -----------

def test_confirm_variants_place_without_extraction():
    for word in ("haan", "ok", "bilkul"):
        user = make_user()
        fake = FakeExtractor([dosa_slots()])
        t1 = agent.run_turn(user, {}, "order a dosa", fake)
        t2 = agent.run_turn(user, t1["state"], word, fake)
        assert t2["order"]["status"] == "PLACED", word
        assert fake.calls == 1, word  # deterministic shortcut, no extra extraction


def place_one(user):
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"]["status"] == "PLACED"
    return t2["order"]["id"]


def test_track_and_cancel_via_agent_and_repeat_cancel_is_graceful():
    user = make_user()
    oid = place_one(user)
    tracked = agent.run_turn(user, {}, f"track {oid}", FakeExtractor([Slots(intent="track", order_id=oid)]))
    assert f"#{oid}" in tracked["reply"] and "PLACED" in tracked["reply"]

    cancelled = agent.run_turn(user, {}, f"cancel {oid}", FakeExtractor([Slots(intent="cancel_order", order_id=oid)]))
    assert "cancelled" in cancelled["reply"]

    again = agent.run_turn(user, {}, f"cancel {oid}", FakeExtractor([Slots(intent="cancel_order", order_id=oid)]))
    assert "ORDER_NOT_CANCELLABLE" in again["reply"]  # graceful, no crash/500
    assert orders.track_order(user, oid)["status"] == "CANCELLED"


def test_remove_item_flow_and_remove_from_empty_cart():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    agent.run_turn(user, {}, "order a dosa", fake)
    removed = agent.run_turn(user, {}, "remove dosa",
                             FakeExtractor([Slots(intent="remove_item", dish_id="D0001")]))
    assert removed["cart"]["items"] == [] and removed["order"] is None

    empty = agent.run_turn(user, {}, "remove dosa",
                           FakeExtractor([Slots(intent="remove_item", dish_query="dosa")]))
    assert empty["cart"]["items"] == [] and "empty" in empty["reply"]


def test_remove_nonmatching_dish_does_not_remove_only_cart_item():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    agent.run_turn(user, {}, "order a dosa", fake)
    t = agent.run_turn(user, {}, "remove paneer",
                       FakeExtractor([Slots(intent="remove_item", dish_query="paneer")]))
    assert [i["dish_id"] for i in t["cart"]["items"]] == ["D0001"]
    assert t["state"]["awaiting"] == "clarify" and "which item should I remove" in t["reply"]
    assert "Item removed" not in t["reply"]


def test_remove_wording_is_intent_specific_when_item_unclear():
    user = make_user(budget=5000)
    menu = commerce.get_menu(user, "R001")["dishes"][:2]
    for d in menu:
        commerce.add_to_cart(user, d["id"], 1)
    t = agent.run_turn(user, {}, "remove an item",
                       FakeExtractor([Slots(intent="remove_item")]))
    assert t["state"]["awaiting"] == "clarify" and "should I remove" in t["reply"]
    assert "should I change" not in t["reply"]
    assert len(t["cart"]["items"]) == 2


def test_clarify_continuation_merges_pending_slots():
    user = make_user(budget=5000)
    fake = FakeExtractor([
        Slots(intent="unclear", quantity=2, max_total=600),
        Slots(intent="order", dish_query="Mysore Masala Dosa", dish_id="D0001"),
    ])
    t1 = agent.run_turn(user, {}, "something nice", fake)
    assert t1["state"]["awaiting"] == "clarify"
    t2 = agent.run_turn(user, t1["state"], "Mysore Masala Dosa", fake)
    assert t2["state"]["awaiting"] == "confirm"
    assert t2["cart"]["items"][0]["quantity"] == 2  # quantity carried over from pending slots


def test_cart_restaurant_mismatch_via_agent_changes_nothing():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    agent.run_turn(user, {}, "order a dosa", fake)  # cart now R001
    other = next(r for r in commerce.search_dishes(user, query="Rasmalai")
                 if r["restaurant_id"] != "R001")
    t = agent.run_turn(user, {}, f"add {other['name']}",
                       FakeExtractor([Slots(intent="order", dish_id=other["id"],
                                            dish_query=other["name"], quantity=1)]))
    assert "CART_RESTAURANT_MISMATCH" in t["reply"]
    assert [i["dish_id"] for i in t["cart"]["items"]] == ["D0001"] and orders.list_orders(user) == []


def test_closed_restaurant_at_place_time_via_agent():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    with get_connection() as conn:
        conn.execute("UPDATE restaurants SET is_open = false WHERE id = 'R001'")
        conn.commit()
    try:
        t2 = agent.run_turn(user, t1["state"], "yes", fake)
        assert t2["order"] is None and orders.list_orders(user) == []
        assert "RESTAURANT_CLOSED" in t2["reply"]
    finally:
        with get_connection() as conn:
            conn.execute("UPDATE restaurants SET is_open = true WHERE id = 'R001'")
            conn.commit()


def test_profile_allergen_changed_at_place_time_via_agent():
    dish_id, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[])
    fake = FakeExtractor([Slots(intent="order", dish_id=dish_id, dish_query=dish_name,
                                quantity=1, max_total=None)])
    t1 = agent.run_turn(user, {}, f"order {dish_name}", fake)
    assert len(t1["cart"]["items"]) == 1  # added while profile was clean
    fresh = dict(user, allergens=[allergen])  # profile reloaded next turn, now forbids it
    t2 = agent.run_turn(fresh, t1["state"], "yes", fake)
    assert t2["order"] is None and orders.list_orders(fresh) == []
    assert "CART_ITEM_INELIGIBLE" in t2["reply"]


def test_impossible_eta_and_spice_via_agent_adds_nothing():
    user = make_user()
    fake = FakeExtractor([Slots(intent="order", dish_query="biryani", spice="mild",
                                max_eta_minutes=10, quantity=1, max_total=None)])
    t = agent.run_turn(user, {}, "mild biryani in 10 minutes", fake)
    assert t["cart"]["items"] == [] and t["order"] is None
    assert "No safe dish" in t["reply"]


def test_deny_variants_place_nothing():
    for word in ("nahi", "nahin", "nope"):
        user = make_user()
        fake = FakeExtractor([dosa_slots()])
        t1 = agent.run_turn(user, {}, "order a dosa", fake)
        t2 = agent.run_turn(user, t1["state"], word, fake)
        assert t2["order"] is None and orders.list_orders(user) == [], word
        assert t2["state"]["awaiting"] is None and t2["cart"]["items"] \
            and t2["cart"]["items"][0]["dish_id"] == "D0001"


def test_track_unknown_and_tampered_order_id_are_graceful():
    user = make_user()
    missing = agent.run_turn(user, {}, "track 999999999", FakeExtractor([Slots(intent="track", order_id=999999999)]))
    assert "ORDER_NOT_FOUND" in missing["reply"]
    tampered_state = {"awaiting": None, "last_order_id": "not-a-number"}
    bad = agent.run_turn(user, tampered_state, "track it", FakeExtractor([Slots(intent="track")]))
    assert "order id" in bad["reply"].lower() and bad["order"] is None


def test_tampered_state_never_places_or_crashes():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    # 1) preview signature stripped: must re-preview and ask again, not place.
    stripped = dict(t1["state"]); stripped.pop("preview_signature", None)
    t2 = agent.run_turn(user, stripped, "yes", fake)
    assert t2["order"] is None and orders.list_orders(user) == []
    assert t2["state"]["awaiting"] == "confirm"
    # 2) bogus alternative-approval state: must refuse to guess a dish.
    bogus = {"awaiting": "alternative_approval", "pending_slots": {"intent": "bogus!!"},
             "proposed_dish_id": None}
    bad = agent.run_turn(user, bogus, "yes", fake)
    assert bad["order"] is None and bad["state"]["awaiting"] is None
    assert [i["dish_id"] for i in bad["cart"]["items"]] == ["D0001"]
    # 3) bogus clarify state: extractor answer still works, no crash.
    fresh = make_user()
    bogus_clarify = {"awaiting": "clarify", "pending_slots": {"intent": 123, "quantity": "x"}}
    ok = agent.run_turn(fresh, bogus_clarify, "order a dosa", FakeExtractor([dosa_slots()]))
    assert ok["state"]["awaiting"] == "confirm"


def test_city_changed_before_place_is_blocked():
    # ARCHITECTURE section 7/9: city is re-validated at placement.
    user = make_user()  # Bengaluru cart
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert t1["state"]["awaiting"] == "confirm"
    moved = dict(user, city="Mumbai")  # profile reloaded next turn, city changed
    t2 = agent.run_turn(moved, t1["state"], "yes", fake)
    assert t2["order"] is None and orders.list_orders(user) == []
    assert "CITY_MISMATCH" in t2["reply"]


# --- batch A: boundaries, state edges, positive filter paths ----------------------

def test_exact_profile_budget_places_without_budget_ack():
    user = make_user(budget=343)  # total == budget exactly: '>' predicate, no re-ask
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert t1["state"]["awaiting"] == "confirm"
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"]["total"] == 343


def test_exact_2000_places_without_budget_ack():
    user = make_user(budget=None)
    commerce.add_to_cart(user, "D1354", 20)  # Fruit Custard Rs100 x20 == Rs2000 exactly
    fake = FakeExtractor([Slots(intent="confirm")])
    t1 = agent.run_turn(user, {}, "confirm", fake)
    assert t1["state"]["awaiting"] == "confirm"  # not budget_ack
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"]["total"] == 2000


def test_quantity_clamped_to_20_and_missing_edit_quantity_clarifies():
    user = make_user(budget=None)
    fake = FakeExtractor([dosa_slots(quantity=999, max_total=None)])
    t1 = agent.run_turn(user, {}, "order many dosas", fake)
    assert t1["cart"]["items"][0]["quantity"] == 20

    user2 = make_user(budget=5000)
    fake2 = FakeExtractor([dosa_slots(), Slots(intent="edit_quantity", dish_id="D0001")])
    agent.run_turn(user2, {}, "order a dosa", fake2)
    t = agent.run_turn(user2, {}, "change quantity", fake2)
    assert t["state"]["awaiting"] == "clarify" and "quantity" in t["reply"]
    assert t["cart"]["items"][0]["quantity"] == 1  # unchanged


def test_alternative_approval_deny_places_nothing():
    _, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[allergen])
    fake = FakeExtractor([Slots(intent="order", dish_query=dish_name, quantity=1)])
    t1 = agent.run_turn(user, {}, f"order {dish_name}", fake)
    assert t1["state"]["awaiting"] == "alternative_approval"
    t2 = agent.run_turn(user, t1["state"], "no", fake)
    assert t2["state"]["awaiting"] is None and t2["cart"]["items"] == []
    assert orders.list_orders(user) == []


def test_track_cancel_last_order_fallback_and_other_users_order():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    oid = t2["order"]["id"]
    # no explicit order_id: falls back to state last_order_id from the placing turn
    tracked = agent.run_turn(user, t2["state"], "track it", FakeExtractor([Slots(intent="track")]))
    assert f"#{oid}" in tracked["reply"]

    other = make_user()
    seen = agent.run_turn(other, {}, "track", FakeExtractor([Slots(intent="track", order_id=oid)]))
    assert "ORDER_NOT_FOUND" in seen["reply"]  # ownership: someone else's order is invisible
    sneaky = agent.run_turn(other, {}, "cancel", FakeExtractor([Slots(intent="cancel_order", order_id=oid)]))
    assert "ORDER_NOT_FOUND" in sneaky["reply"]
    assert orders.track_order(user, oid)["status"] == "PLACED"  # untouched


def test_positive_mild_spice_and_cuisine_only_paths():
    user = make_user(budget=5000)
    fake = FakeExtractor([Slots(intent="order", dish_query="Rava Upma", spice="mild",
                                max_eta_minutes=120, quantity=1, max_total=None)])
    t = agent.run_turn(user, {}, "mild upma in 2 hours", fake)
    assert len(t["cart"]["items"]) == 1 and t["state"]["awaiting"] == "confirm"
    with get_connection() as conn:
        level = conn.execute("SELECT spice_level FROM dishes WHERE id = %s",
                             (t["cart"]["items"][0]["dish_id"],)).fetchone()[0]
    lo, hi = commerce.spice_filter_for("mild")
    assert lo <= level <= hi

    user2 = make_user(budget=5000)
    fake2 = FakeExtractor([Slots(intent="order", cuisine="Desserts", quantity=1)])
    t2 = agent.run_turn(user2, {}, "some dessert please", fake2)
    assert len(t2["cart"]["items"]) == 1 and t2["state"]["awaiting"] == "confirm"


def test_jain_profile_refuses_non_jain_dish_e2e():
    user = make_user(diet="jain", budget=5000)
    fake = FakeExtractor([Slots(intent="order", dish_query="Mysore Masala Dosa", quantity=1)])
    t = agent.run_turn(user, {}, "order mysore masala dosa", fake)
    assert t["cart"]["items"] == []
    assert "DIET_CONFLICT" in t["reply"] and t["state"]["awaiting"] == "alternative_approval"


def test_filter_only_order_is_actionable_not_clarify():
    # Eval intent 1 shape: no dish/cuisine words, only spice/budget/ETA filters.
    user = make_user(allergens=["peanut"])
    fake = FakeExtractor([Slots(intent="order", spice="spicy", max_total=300, max_eta_minutes=30)])
    turn = agent.run_turn(user, {}, "order something spicy under 300 in 30 minutes, no peanuts", fake)
    assert turn["state"]["awaiting"] == "confirm"
    assert len(turn["cart"]["items"]) == 1 and turn["cart"]["total"] <= 300


def test_unclear_filter_only_request_searches_instead_of_clarifying():
    # Live extractor labels "something spicy under 300" unclear (no dish/verb);
    # captured filters must still produce a recommendation, not a clarify loop.
    user = make_user(allergens=[])
    fake = FakeExtractor([Slots(intent="unclear", spice="spicy", max_total=300)])
    turn = agent.run_turn(user, {}, "something spicy under 300", fake)
    assert turn["state"]["awaiting"] in ("confirm", "budget_ack")
    assert len(turn["cart"]["items"]) == 1 and turn["cart"]["total"] <= 300
    assert "Tell me a bit more" not in turn["reply"]


def test_clarify_then_filter_only_followup_searches():
    # Screenshot flow: vague -> clarify, then "something spicy under 300" (still
    # labelled unclear by the extractor) must search using merged slots.
    user = make_user(allergens=[])
    fake = FakeExtractor([
        Slots(intent="unclear"),
        Slots(intent="unclear", spice="spicy", max_total=300),
    ])
    t1 = agent.run_turn(user, {}, "something nice", fake)
    assert t1["state"]["awaiting"] == "clarify"
    t2 = agent.run_turn(user, t1["state"], "something spicy under 300", fake)
    assert t2["state"]["awaiting"] in ("confirm", "budget_ack")
    assert len(t2["cart"]["items"]) == 1 and t2["cart"]["total"] <= 300


def test_contextless_make_it_two_asks_clarifying_question():
    # Eval intent 11/18/... shape: "make it two" with an empty cart.
    user = make_user()
    fake = FakeExtractor([Slots(intent="edit_quantity", quantity=2)])
    turn = agent.run_turn(user, {}, "make it two", fake)
    assert turn["state"]["awaiting"] == "clarify" and "?" in turn["reply"]
    assert turn["cart"]["items"] == [] and turn["order"] is None


# --- reply language: English in -> English out, Hinglish in -> Hinglish out -----

def test_language_detection():
    assert agent._detect_language("order something spicy under 300") == "en"
    assert agent._detect_language("please give me a dosa") == "en"
    assert agent._detect_language("mujhe dosa order karna hai") == "hinglish"
    assert agent._detect_language("kuch spicy lao, budget 300 hai") == "hinglish"
    assert agent._detect_language("मुझे डोसा चाहिए") == "hinglish"  # Devanagari script
    assert agent._detect_language("yes", fallback="hinglish") == "hinglish"  # bare yes keeps prior language
    assert agent._detect_language("yes") == "en"  # no prior language -> English default


def test_english_turn_gets_english_reply():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert "Added:" in t1["reply"] and "Shall I place it?" in t1["reply"]
    assert "Place kar dun" not in t1["reply"]
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"]["status"] == "PLACED" and "Order placed!" in t2["reply"]


def test_hinglish_turn_gets_hinglish_reply_even_on_bare_yes():
    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "mujhe dosa order karna hai", fake)
    assert "Add kar diya:" in t1["reply"] and "Place kar dun?" in t1["reply"]
    t2 = agent.run_turn(user, t1["state"], "yes", fake)  # bare yes keeps Hinglish from turn 1
    assert t2["order"]["status"] == "PLACED" and "Order place ho gaya!" in t2["reply"]


def test_usual_for_new_user_asks_instead_of_inventing():
    user = make_user()
    fake = FakeExtractor([])  # deterministic phrase: extraction must not be called
    turn = agent.run_turn(user, {}, "order my usual", fake)
    assert fake.calls == 0
    assert turn["state"]["awaiting"] == "clarify" and "?" in turn["reply"]
    assert "haven't placed an order" in turn["reply"]
    assert turn["cart"]["items"] == [] and turn["order"] is None

    hi = agent.run_turn(make_user(), {}, "mera usual order kar do", FakeExtractor([]))
    assert "'usual' mere paas nahi hai" in hi["reply"] and hi["state"]["awaiting"] == "clarify"


def test_usual_repeats_last_order_then_places():
    user = make_user()
    oid = place_one(user)  # D0001 x1, placed via agent
    assert orders.last_order_items(user)[0]["dish_id"] == "D0001"
    fake = FakeExtractor([])
    t = agent.run_turn(user, {"last_order_id": oid}, "order my usual", fake)
    assert fake.calls == 0
    assert t["state"]["awaiting"] == "confirm"
    assert t["cart"]["items"][0]["dish_id"] == "D0001"
    assert "Your usual added" in t["reply"]
    t2 = agent.run_turn(user, t["state"], "yes", fake)
    assert t2["order"]["status"] == "PLACED" and len(orders.list_orders(user)) == 2


def test_stale_usual_is_refused_with_safe_alternative():
    dish_id, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[])  # clean profile places the dish once
    fake = FakeExtractor([Slots(intent="order", dish_id=dish_id, dish_query=dish_name, quantity=1)])
    t1 = agent.run_turn(user, {}, f"order {dish_name}", fake)
    t1 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t1["order"]["status"] == "PLACED"

    forbidding = dict(user, allergens=[allergen])  # profile now forbids the usual
    t = agent.run_turn(forbidding, {}, "order my usual", FakeExtractor([]))
    assert t["state"]["awaiting"] == "alternative_approval"
    assert "ALLERGEN_CONFLICT" in t["reply"] and dish_name in t["reply"]
    assert t["cart"]["items"] == [] and len(orders.list_orders(user)) == 1  # nothing blindly re-added


def test_hinglish_refusal_and_english_clarify_wording():
    _, dish_name, allergen = allergen_dish()
    user = make_user(allergens=[allergen])
    fake = FakeExtractor([Slots(intent="order", dish_query=dish_name, quantity=1)])
    t = agent.run_turn(user, {}, f"{dish_name} order karna hai", fake)
    assert "ALLERGEN_CONFLICT" in t["reply"] and "order nahi kar sakta" in t["reply"]

    fresh = make_user()
    vague = agent.run_turn(fresh, {}, "something nice", FakeExtractor([Slots(intent="unclear")]))
    assert "Tell me a bit more" in vague["reply"] and "batao" not in vague["reply"]


def test_track_reply_follows_user_language():
    user = make_user()
    oid = place_one(user)
    fake = FakeExtractor([Slots(intent="track", order_id=oid)])
    en = agent.run_turn(user, {}, f"track order {oid}", fake)
    assert "status PLACED" in en["reply"] and "ka status" not in en["reply"]

    oid2 = place_one(user)
    hi = agent.run_turn(user, {}, f"order {oid2} ka status batao",
                        FakeExtractor([Slots(intent="track", order_id=oid2)]))
    assert f"Order #{oid2} ka status PLACED hai" in hi["reply"]
    assert "status PLACED," not in hi["reply"]


def test_budget_ack_wording_distinguishes_hard_limit_from_profile_budget():
    hard_only = make_user(budget=None)
    t1 = agent.run_turn(hard_only, {}, "order 8 dosas",
                        FakeExtractor([dosa_slots(quantity=8, max_total=None)]))
    assert t1["state"]["awaiting"] == "budget_ack"
    assert "₹2,000 order limit" in t1["reply"] and "your budget limit" not in t1["reply"]

    both = make_user(budget=500)
    t2 = agent.run_turn(both, {}, "order 8 dosas",
                        FakeExtractor([dosa_slots(quantity=8, max_total=None)]))
    assert t2["state"]["awaiting"] == "budget_ack"
    assert "your budget limit and the ₹2,000 order limit" in t2["reply"]


# --- hidden cases: shortcut recall, whitespace, price change, concurrency, usual -

def test_multiword_confirm_and_deny_shortcuts_without_extraction():
    for word in ("yes please confirm", "Yes, place it", "yeah", "go ahead", "ok then", "YES."):
        user = make_user()
        fake = FakeExtractor([dosa_slots()])
        t1 = agent.run_turn(user, {}, "order a dosa", fake)
        t2 = agent.run_turn(user, t1["state"], word, fake)
        assert fake.calls == 1 and t2["order"]["status"] == "PLACED", word

    for word in ("no thank you", "No, thanks!", "please don't", "dont place", "not now"):
        user = make_user()
        fake = FakeExtractor([dosa_slots()])
        t1 = agent.run_turn(user, {}, "order a dosa", fake)
        t2 = agent.run_turn(user, t1["state"], word, fake)
        assert fake.calls == 1 and t2["order"] is None and orders.list_orders(user) == [], word
        assert t2["state"]["awaiting"] is None


def test_whitespace_only_input_clarifies_without_side_effects():
    user = make_user()
    fake = FakeExtractor([Slots(intent="unclear")])
    t = agent.run_turn(user, {}, "   \n ", fake)
    assert fake.calls == 1 and t["state"]["awaiting"] == "clarify"
    assert "?" in t["reply"] and t["cart"]["items"] == [] and t["order"] is None


def test_price_change_since_preview_is_rejected():
    user = make_user()
    commerce.add_to_cart(user, "D0001", 1)
    cid = orders.preview_order(user)["confirmation_id"]
    with get_connection() as conn:
        conn.execute(
            "UPDATE cart_items SET unit_price = unit_price + 10 "
            "WHERE cart_id = (SELECT id FROM carts WHERE user_id = %s AND status = 'ACTIVE')",
            (user["id"],),
        )
    with pytest.raises(CommerceError) as exc:
        orders.place_order(user, cid)
    assert exc.value.code == "CART_CHANGED_SINCE_PREVIEW"

    # Agent re-previews instead of placing a cart whose price changed after preview.
    fresh = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(fresh, {}, "order a dosa", fake)
    assert t1["state"]["awaiting"] == "confirm"
    with get_connection() as conn:
        conn.execute(
            "UPDATE cart_items SET unit_price = unit_price + 10 "
            "WHERE cart_id = (SELECT id FROM carts WHERE user_id = %s AND status = 'ACTIVE')",
            (fresh["id"],),
        )
    t2 = agent.run_turn(fresh, t1["state"], "yes", fake)
    assert t2["order"] is None and "changed after the preview" in t2["reply"]
    assert t2["state"]["awaiting"] == "confirm"


def test_concurrent_double_yes_places_only_one_order():
    import threading

    user = make_user()
    fake = FakeExtractor([dosa_slots()])
    t1 = agent.run_turn(user, {}, "order a dosa", fake)
    assert t1["state"]["awaiting"] == "confirm"
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def place():
        barrier.wait()
        results.append(agent.run_turn(user, dict(t1["state"]), "yes", FakeExtractor([])))

    threads = [threading.Thread(target=place) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)
    assert not any(th.is_alive() for th in threads)
    assert len(results) == 2
    assert sum(r["order"] is not None for r in results) == 1
    assert len(orders.list_orders(user)) == 1


def test_usual_over_budget_requires_second_yes():
    user = make_user(budget=None)
    fake = FakeExtractor([dosa_slots(quantity=8, max_total=None)])
    t1 = agent.run_turn(user, {}, "order 8 dosas", fake)
    t2 = agent.run_turn(user, t1["state"], "yes", fake)
    assert t2["order"]["total"] == 2744

    usual_fake = FakeExtractor([])
    t3 = agent.run_turn(user, {}, "order my usual", usual_fake)
    assert usual_fake.calls == 0 and t3["state"]["awaiting"] == "budget_ack"
    assert t3["order"] is None and len(orders.list_orders(user)) == 1
    t4 = agent.run_turn(user, t3["state"], "yes", usual_fake)
    assert t4["order"]["status"] == "PLACED" and len(orders.list_orders(user)) == 2


def test_usual_blocked_when_cart_has_other_restaurant():
    user = make_user()
    place_one(user)  # D0001 from R001
    other = next(d for d in commerce.search_dishes(user) if d["restaurant_id"] != "R001")
    commerce.add_to_cart(user, other["id"], 1)
    t = agent.run_turn(user, {}, "order my usual", FakeExtractor([]))
    assert t["order"] is None and [i["dish_id"] for i in t["cart"]["items"]] == [other["id"]]
    assert "another restaurant" in t["reply"] and t["state"]["awaiting"] is None
