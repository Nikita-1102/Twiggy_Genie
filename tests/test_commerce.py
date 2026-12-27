"""Step 5 tests: commerce service (pure helpers + DB integration).

Prerequisite: docker compose up -d --wait && uv run python scripts/seed_db.py
"""

import uuid

import pytest

from twiggy_genie import auth, commerce
from twiggy_genie.database import get_connection
from twiggy_genie.security import hash_password


def make_user(diet="veg", allergens=None, city="Bengaluru"):
    return auth.create_user(
        email=f"commerce-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("supersecret1"),
        name="Commerce Test",
        diet=diet,
        allergens=allergens or [],
        city=city,
    )


def first_dish_id(where_sql, params=()):
    with get_connection() as conn:
        row = conn.execute(f"SELECT d.id FROM dishes d {where_sql} LIMIT 1", params).fetchone()
    assert row is not None, "test precondition: seeded dish missing"
    return row[0]


# --- pure helpers ---------------------------------------------------------------

def test_haversine_known_distance():
    assert commerce.haversine_km(0, 0, 0, 0) == 0
    one_degree = commerce.haversine_km(0, 0, 0, 1)
    assert 111.0 < one_degree < 111.4


def test_city_centre_fallback():
    user = {"city": "Bengaluru", "lat": None, "lng": None}
    assert commerce.user_location(user) == (12.9619, 77.5959)
    with_coords = {"city": "Bengaluru", "lat": 13.0, "lng": 77.6}
    assert commerce.user_location(with_coords) == (13.0, 77.6)


def test_diet_matrix():
    veg = {"veg_type": "veg", "jain_friendly": True}
    veg_not_jain = {"veg_type": "veg", "jain_friendly": False}
    egg = {"veg_type": "egg", "jain_friendly": False}
    nonveg = {"veg_type": "nonveg", "jain_friendly": False}
    assert commerce.passes_diet(veg, "veg")
    assert not commerce.passes_diet(egg, "veg")
    assert commerce.passes_diet(egg, "eggetarian")
    assert not commerce.passes_diet(nonveg, "eggetarian")
    assert commerce.passes_diet(veg, "jain")
    assert not commerce.passes_diet(veg_not_jain, "jain")
    assert all(commerce.passes_diet(d, "nonveg") for d in (veg, egg, nonveg))


def test_allergen_conflict_case_insensitive():
    dish = {"allergens": ["Peanut", "dairy"]}
    assert commerce.allergen_conflict(dish, ["peanut"])
    assert not commerce.allergen_conflict(dish, ["soy"])


def test_spice_filter_mapping():
    assert commerce.spice_filter_for("bland") == (0, 1)
    assert commerce.spice_filter_for("mild") == (1, 2)
    assert commerce.spice_filter_for("spicy") == (4, 5)
    assert commerce.spice_filter_for("very spicy") == (5, 5)
    assert commerce.spice_filter_for(None) == (0, 5)


# --- DB integration ---------------------------------------------------------------

def test_search_restaurants_open_city_only():
    user = make_user(city="Bengaluru")
    results = commerce.search_restaurants(user)
    assert results, "expected Bengaluru restaurants"
    assert all(r["city"] == "Bengaluru" and r["is_open"] for r in results)
    assert "R013" not in {r["id"] for r in results}  # closed


def test_get_menu_safe_and_filtered_out():
    user = make_user(diet="veg", allergens=["peanut"])
    menu = commerce.get_menu(user, "R001")
    assert menu["restaurant"]["id"] == "R001"
    ids = {d["id"] for d in menu["dishes"]}
    assert "D0001" in ids  # Mysore Masala Dosa: veg, no allergens
    for d in menu["dishes"]:
        assert d["veg_type"] == "veg"
        assert "peanut" not in [a.lower() for a in d["allergens"]]
    reasons = {f["dish_id"]: f["reason"] for f in menu["filtered_out"]}
    assert reasons.get("D0002") == "DIET_CONFLICT"  # Chettinad Chicken (nonveg)


def test_get_menu_other_city_not_found():
    user = make_user(city="Bengaluru")
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.get_menu(user, "R002")  # Mumbai restaurant
    assert exc.value.code == "RESTAURANT_NOT_FOUND"


def test_search_dishes_intent1_constraints():
    user = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")
    results = commerce.search_dishes(
        user, min_spice=4, max_price=300, max_eta_minutes=30
    )
    assert results, "intent 1 must be satisfiable in Bengaluru"
    for d in results:
        assert d["spice_level"] >= 4
        assert d["price"] < 300
        assert d["eta_minutes"] <= 30
        assert "peanut" not in [a.lower() for a in d["allergens"]]


def test_search_matches_plural_query_tokens():
    # Plural query tokens must match singular dish names. (Intent 5 asks for
    # Pune, where the dataset has no Paneer Biryani at all — a dataset gap the
    # eval reports honestly; Hyderabad is where the dish actually exists.)
    user = make_user(diet="veg", city="Hyderabad")
    results = commerce.search_dishes(user, query="paneer biryanis")
    assert results and all("paneer" in d["name"].lower() for d in results)


def test_jain_user_cart_view_does_not_crash():
    # Regression (found by Step 11 eval, intent 9): _cart_view must select
    # jain_friendly, or passes_diet KeyErrors for jain users at add/get cart.
    user = make_user(diet="jain", city="Delhi")
    dish_id = commerce.search_dishes(user)[0]["id"]
    cart = commerce.add_to_cart(user, dish_id)
    assert cart["items"][0]["eligible"] is True
    assert commerce.get_cart(user)["items"][0]["dish_id"] == dish_id


def test_add_to_cart_and_total():
    user = make_user(diet="veg")
    cart = commerce.add_to_cart(user, "D0001", quantity=2)
    assert cart["restaurant_id"] == "R001"
    assert cart["total"] == 2 * 343
    assert cart["items"][0]["eligible"] is True


def test_add_to_cart_diet_conflict():
    user = make_user(diet="veg")
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.add_to_cart(user, "D0002")  # nonveg
    assert exc.value.code == "DIET_CONFLICT"


def test_add_to_cart_allergen_conflict():
    dish_id = first_dish_id(
        "JOIN restaurants r ON r.id = d.restaurant_id "
        "WHERE r.city = 'Bengaluru' AND r.is_open AND 'peanut' = ANY(d.allergens) AND d.veg_type = 'veg'"
    )
    user = make_user(diet="veg", allergens=["peanut"])
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.add_to_cart(user, dish_id)
    assert exc.value.code == "ALLERGEN_CONFLICT"


def test_add_to_cart_closed_restaurant():
    dish_id = first_dish_id("WHERE d.restaurant_id = 'R013'")  # closed (Bengaluru)
    user = make_user(diet="nonveg", city="Bengaluru")
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.add_to_cart(user, dish_id)
    assert exc.value.code == "RESTAURANT_CLOSED"


def test_add_to_cart_restaurant_mismatch_keeps_cart():
    user = make_user(diet="nonveg")
    commerce.add_to_cart(user, "D0002")  # R001 first
    other = first_dish_id(
        "JOIN restaurants r ON r.id = d.restaurant_id "
        "WHERE r.city = 'Bengaluru' AND r.is_open AND d.restaurant_id != 'R001'"
    )
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.add_to_cart(user, other)
    assert exc.value.code == "CART_RESTAURANT_MISMATCH"
    assert commerce.get_cart(user)["restaurant_id"] == "R001"


def test_update_and_remove_item_clears_restaurant():
    user = make_user(diet="veg")
    commerce.add_to_cart(user, "D0001", quantity=1)
    cart = commerce.update_cart_item(user, "D0001", 3)
    assert cart["total"] == 3 * 343
    cart = commerce.remove_cart_item(user, "D0001")
    assert cart["items"] == [] and cart["total"] == 0 and cart["restaurant_id"] is None


def test_cart_item_flagged_ineligible_after_profile_change():
    with get_connection() as conn:
        row = conn.execute(
            "SELECT d.id, d.allergens FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
            "WHERE r.id = 'R001' AND d.veg_type = 'veg' AND array_length(d.allergens, 1) > 0 LIMIT 1"
        ).fetchone()
    dish_id, allergens = row[0], row[1]
    user = make_user(diet="veg", allergens=[])
    commerce.add_to_cart(user, dish_id)
    auth.update_profile(user["id"], {"allergens": allergens})
    fresh_user = auth.get_user_by_email(user["email"])  # jaisa har request par token se resolve hota hai
    cart = commerce.get_cart(fresh_user)
    assert cart["items"][0]["eligible"] is False
