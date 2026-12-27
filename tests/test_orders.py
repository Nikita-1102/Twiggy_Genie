"""Step 7 tests: orders, confirmation flow, simulator (real Postgres)."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from twiggy_genie import auth, commerce, orders, simulator
from twiggy_genie.app import app
from twiggy_genie.commerce import CommerceError
from twiggy_genie.database import get_connection
from twiggy_genie.security import hash_password


def make_user(diet="veg", allergens=None, city="Bengaluru", budget=None):
    return auth.create_user(
        email=f"orders-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("supersecret1"),
        name="Orders Test",
        diet=diet,
        allergens=allergens or [],
        city=city,
        budget=budget,
    )


def backdate_order(order_id: int, seconds: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE orders SET placed_at = now() - (%s || ' seconds')::interval WHERE id = %s",
            (seconds, order_id),
        )


def place_simple_order(user):
    commerce.add_to_cart(user, "D0001", 1)
    preview = orders.preview_order(user)
    assert preview["confirmation_id"]
    return orders.place_order(user, preview["confirmation_id"])


# --- simulator (pure) -------------------------------------------------------------

def test_simulator_thresholds():
    placed = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert simulator.status_at(placed, "PLACED", placed + timedelta(seconds=5)) == "PLACED"
    assert simulator.status_at(placed, "PLACED", placed + timedelta(seconds=15)) == "ACCEPTED"
    assert simulator.status_at(placed, "PLACED", placed + timedelta(seconds=30)) == "PREPARING"
    assert simulator.status_at(placed, "PLACED", placed + timedelta(seconds=60)) == "OUT_FOR_DELIVERY"
    assert simulator.status_at(placed, "PLACED", placed + timedelta(seconds=100)) == "DELIVERED"
    assert simulator.status_at(placed, "CANCELLED", placed + timedelta(seconds=500)) == "CANCELLED"


# --- preview / place ------------------------------------------------------------

def test_preview_empty_cart_rejected():
    user = make_user()
    with pytest.raises(CommerceError) as exc:
        orders.preview_order(user)
    assert exc.value.code == "CART_EMPTY"


def test_happy_path_place_and_cart_converted():
    user = make_user()
    order = place_simple_order(user)
    assert order["status"] == "PLACED" and order["total"] == 343
    cart = commerce.get_cart(user)
    assert cart["items"] == [] and cart["restaurant_id"] is None  # converted; fresh active cart


def test_confirmation_replay_rejected():
    user = make_user()
    commerce.add_to_cart(user, "D0001", 1)
    cid = orders.preview_order(user)["confirmation_id"]
    orders.place_order(user, cid)
    with pytest.raises(CommerceError) as exc:
        orders.place_order(user, cid)
    assert exc.value.code == "CONFIRMATION_USED"


def test_expired_and_wrong_user_confirmation():
    user = make_user()
    commerce.add_to_cart(user, "D0001", 1)
    cid = orders.preview_order(user)["confirmation_id"]
    with get_connection() as conn:
        conn.execute("UPDATE confirmations SET expires_at = now() - interval '1 minute' WHERE id = %s", (cid,))
    with pytest.raises(CommerceError) as exc:
        orders.place_order(user, cid)
    assert exc.value.code == "CONFIRMATION_EXPIRED"

    other = make_user()
    commerce.add_to_cart(other, "D0001", 1)
    cid2 = orders.preview_order(other)["confirmation_id"]
    with pytest.raises(CommerceError) as exc2:
        orders.place_order(user, cid2)  # someone else's confirmation
    assert exc2.value.code == "CONFIRMATION_INVALID"


def test_cart_changed_since_preview_rejected():
    user = make_user()
    commerce.add_to_cart(user, "D0001", 1)
    cid = orders.preview_order(user)["confirmation_id"]
    commerce.update_cart_item(user, "D0001", 2)  # mutate after preview
    with pytest.raises(CommerceError) as exc:
        orders.place_order(user, cid)
    assert exc.value.code == "CART_CHANGED_SINCE_PREVIEW"


def test_budget_acknowledge_flow():
    user = make_user(budget=100)  # D0001 costs 343 > 100
    commerce.add_to_cart(user, "D0001", 1)
    first = orders.preview_order(user)  # no acknowledgement yet
    assert first["requires_reconfirmation"] is True
    assert "confirmation_id" not in first
    second = orders.preview_order(user, acknowledge_budget=True)
    assert second["confirmation_id"]
    assert orders.place_order(user, second["confirmation_id"])["total"] == 343


def test_over_2000_requires_acknowledge():
    user = make_user(diet="nonveg")
    commerce.add_to_cart(user, "D0002", 8)  # 8 x 286 = 2288 > 2000
    assert orders.preview_order(user)["requires_reconfirmation"] is True


def test_allergen_change_blocks_place():
    with get_connection() as conn:
        row = conn.execute(
            "SELECT d.id, d.allergens FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
            "WHERE r.id = 'R001' AND d.veg_type = 'veg' AND array_length(d.allergens, 1) > 0 LIMIT 1"
        ).fetchone()
    dish_id, allergen = row[0], row[1][0]
    user = make_user(diet="veg", allergens=[])
    commerce.add_to_cart(user, dish_id)
    cid = orders.preview_order(user)["confirmation_id"]
    auth.update_profile(user["id"], {"allergens": [allergen]})
    fresh = auth.get_user_by_email(user["email"])
    with pytest.raises(CommerceError) as exc:
        orders.place_order(fresh, cid)
    assert exc.value.code == "ALLERGEN_CONFLICT"


# --- track / cancel / simulator DB ----------------------------------------------

def test_track_materialises_all_stages_once():
    user = make_user()
    order = place_simple_order(user)
    backdate_order(order["id"], 100)
    tracked = orders.track_order(user, order["id"])
    assert tracked["status"] == "DELIVERED"
    assert [e["status"] for e in tracked["events"]] == [
        "PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED",
    ]
    tracked2 = orders.track_order(user, order["id"])
    assert len(tracked2["events"]) == 5  # no duplicates on re-read


def test_cancel_early_ok_late_rejected():
    user = make_user()
    order = place_simple_order(user)
    cancelled = orders.cancel_order(user, order["id"])
    assert cancelled["status"] == "CANCELLED"
    backdate_order(order["id"], 500)
    assert orders.track_order(user, order["id"])["status"] == "CANCELLED"  # terminal

    user2 = make_user()
    order2 = place_simple_order(user2)
    backdate_order(order2["id"], 60)  # PREPARING by now
    with pytest.raises(CommerceError) as exc:
        orders.cancel_order(user2, order2["id"])
    assert exc.value.code == "ORDER_NOT_CANCELLABLE"


def test_other_users_order_not_found():
    owner = make_user()
    order = place_simple_order(owner)
    stranger = make_user()
    with pytest.raises(CommerceError) as exc:
        orders.track_order(stranger, order["id"])
    assert exc.value.code == "ORDER_NOT_FOUND"


# --- HTTP layer -------------------------------------------------------------------

def test_order_endpoints_over_http():
    client = TestClient(app)
    r = client.post("/api/auth/signup", json={
        "email": f"http-{uuid.uuid4().hex[:10]}@example.com",
        "password": "supersecret1", "diet": "veg", "city": "Bengaluru", "budget": 100,
    })
    headers = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.post("/api/cart/items", headers=headers, json={"dish_id": "D0001"}).status_code == 201

    preview = client.post("/api/orders/preview", headers=headers, json={})
    assert preview.status_code == 200, preview.text
    assert preview.json()["requires_reconfirmation"] is True  # 343 > budget 100

    preview2 = client.post("/api/orders/preview", headers=headers, json={"acknowledge_budget": True})
    cid = preview2.json()["confirmation_id"]

    placed = client.post("/api/orders", headers=headers, json={"confirmation_id": cid})
    assert placed.status_code == 201, placed.text
    order_id = placed.json()["id"]

    tracked = client.get(f"/api/orders/{order_id}", headers=headers)
    assert tracked.json()["status"] == "PLACED"

    replay = client.post("/api/orders", headers=headers, json={"confirmation_id": cid})
    assert replay.status_code == 409
    assert replay.json()["detail"]["code"] == "CONFIRMATION_USED"
