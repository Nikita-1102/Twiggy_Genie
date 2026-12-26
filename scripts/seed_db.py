"""Step 3 seed: schema + dataset -> Postgres 18.

Run from project root (Postgres must be up: docker compose up -d --wait):
    uv run python scripts/seed_db.py

Idempotent: schema uses IF NOT EXISTS and rows upsert by dataset ID, so
re-running never duplicates (counts stay 120 / 3000). IDs are preserved
exactly as provided (R001..., D0001...) because tests depend on them.
"""

import json
from pathlib import Path

from twiggy_genie.database import get_connection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schema.sql"
DATASET_DIR = ROOT / "dataset"

RESTAURANT_UPSERT = """
INSERT INTO restaurants (id, name, city, cuisine, description, lat, lng, rating, open_hours, is_open, price_band)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name, city = EXCLUDED.city, cuisine = EXCLUDED.cuisine,
    description = EXCLUDED.description, lat = EXCLUDED.lat, lng = EXCLUDED.lng,
    rating = EXCLUDED.rating, open_hours = EXCLUDED.open_hours,
    is_open = EXCLUDED.is_open, price_band = EXCLUDED.price_band
"""

DISH_UPSERT = """
INSERT INTO dishes (id, restaurant_id, name, veg_type, jain_friendly, spice_level, allergens, price, prep_minutes, rating)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (id) DO UPDATE SET
    restaurant_id = EXCLUDED.restaurant_id, name = EXCLUDED.name,
    veg_type = EXCLUDED.veg_type, jain_friendly = EXCLUDED.jain_friendly,
    spice_level = EXCLUDED.spice_level, allergens = EXCLUDED.allergens,
    price = EXCLUDED.price, prep_minutes = EXCLUDED.prep_minutes, rating = EXCLUDED.rating
"""


def apply_schema(conn) -> None:
    statements = [s.strip() for s in SCHEMA_PATH.read_text().split(";\n") if s.strip()]
    # Pehli statement comment-lines se shuru hoti hai, wo Postgres ke liye theek hai.
    for statement in statements:
        conn.execute(statement)


def main() -> None:
    restaurants = json.loads((DATASET_DIR / "restaurants.json").read_text())
    dishes = json.loads((DATASET_DIR / "dishes.json").read_text())
    print(f"[1] dataset loaded: {len(restaurants)} restaurants, {len(dishes)} dishes")

    with get_connection() as conn:
        apply_schema(conn)
        print("[2] schema applied (idempotent)")

        with conn.cursor() as cur:
            cur.executemany(
                RESTAURANT_UPSERT,
                [
                    (
                        r["id"], r["name"], r["city"], r["cuisine"], r["description"],
                        r["lat"], r["lng"], r["rating"], r["open_hours"], r["is_open"], r["price_band"],
                    )
                    for r in restaurants
                ],
            )
            cur.executemany(
                DISH_UPSERT,
                [
                    (
                        d["id"], d["restaurant_id"], d["name"], d["veg_type"], d["jain_friendly"],
                        d["spice_level"], d["allergens"], d["price"], d["prep_minutes"], d["rating"],
                    )
                    for d in dishes
                ],
            )
        print(f"[3] upserted {len(restaurants)} restaurants + {len(dishes)} dishes")

        # Verify from the database itself, not from the files.
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM restaurants")
            n_restaurants = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM dishes")
            n_dishes = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM dishes WHERE restaurant_id = 'R001'")
            r001_dishes = cur.fetchone()[0]
            cur.execute("SELECT id, name, price FROM dishes WHERE id = 'D0001'")
            d0001 = cur.fetchone()
            cur.execute("SELECT count(*) FROM restaurants WHERE is_open = FALSE")
            closed = cur.fetchone()[0]

    print(f"[4] db counts: restaurants={n_restaurants}, dishes={n_dishes}, closed={closed}")
    print(f"[5] spot checks: R001 dishes={r001_dishes}, D0001={d0001}")

    assert n_restaurants == 120, n_restaurants
    assert n_dishes == 3000, n_dishes
    assert r001_dishes == 25, r001_dishes
    assert d0001 is not None and d0001[0] == "D0001"
    print("SEED PASS")


if __name__ == "__main__":
    main()
