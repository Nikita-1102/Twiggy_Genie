"""Step 6 tests: REST API over the commerce service (real Postgres)."""

import uuid

from fastapi.testclient import TestClient

from twiggy_genie.app import app
from twiggy_genie.database import get_connection


def make_user(diet="veg", allergens=None, city="Bengaluru"):
    """Fresh client (isolated cookies) + signed-up user token."""
    client = TestClient(app)
    r = client.post("/api/auth/signup", json={
        "email": f"api-{uuid.uuid4().hex[:10]}@example.com",
        "password": "supersecret1",
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
    })
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    return client, {"Authorization": f"Bearer {token}"}


def test_restaurants_requires_auth():
    assert TestClient(app).get("/api/restaurants").status_code == 401


def test_search_restaurants_and_menu():
    client, headers = make_user(city="Bengaluru")
    r = client.get("/api/restaurants", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] > 0
    assert all(x["city"] == "Bengaluru" and x["is_open"] for x in body["restaurants"])
    assert "R013" not in {x["id"] for x in body["restaurants"]}  # closed

    menu = client.get("/api/restaurants/R001/menu", headers=headers).json()
    ids = {d["id"] for d in menu["dishes"]}
    assert "D0001" in ids
    reasons = {f["dish_id"]: f["reason"] for f in menu["filtered_out"]}
    assert reasons.get("D0002") == "DIET_CONFLICT"

    other_city = client.get("/api/restaurants/R002/menu", headers=headers)  # Mumbai
    assert other_city.status_code == 404
    assert other_city.json()["detail"]["code"] == "RESTAURANT_NOT_FOUND"


def test_search_dishes_intent1():
    client, headers = make_user(diet="veg", allergens=["peanut"])
    r = client.get(
        "/api/dishes/search",
        headers=headers,
        params={"min_spice": 4, "max_price": 300, "max_eta_minutes": 30},
    )
    assert r.status_code == 200, r.text
    dishes = r.json()["dishes"]
    assert dishes
    for d in dishes:
        assert d["spice_level"] >= 4 and d["price"] < 300 and d["eta_minutes"] <= 30


def test_cart_flow_over_http():
    client, headers = make_user(diet="veg", allergens=["peanut"])
    added = client.post("/api/cart/items", headers=headers, json={"dish_id": "D0001", "quantity": 2})
    assert added.status_code == 201, added.text
    assert added.json()["total"] == 686

    # Diet conflict -> 409 with stable code.
    conflict = client.post("/api/cart/items", headers=headers, json={"dish_id": "D0002"})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "DIET_CONFLICT"

    # Patch quantity, then delete.
    patched = client.patch("/api/cart/items/D0001", headers=headers, json={"quantity": 1})
    assert patched.json()["total"] == 343
    deleted = client.delete("/api/cart/items/D0001", headers=headers)
    assert deleted.json()["items"] == [] and deleted.json()["restaurant_id"] is None


def test_add_unknown_dish_404():
    client, headers = make_user()
    r = client.post("/api/cart/items", headers=headers, json={"dish_id": "D9999"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "DISH_NOT_FOUND"


def test_postman_collection_file_is_valid():
    import json
    from pathlib import Path

    collection = json.loads(
        (Path(__file__).resolve().parents[1] / "postman" / "twiggy-genie.postman_collection.json").read_text()
    )
    names = {item["name"] for item in collection["item"]}
    assert "Eval Token (contract)" in names
    assert "View Cart" in names
    assert len(collection["item"]) >= 10
