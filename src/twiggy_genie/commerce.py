"""Commerce service (Step 5): search, menu, cart — one logic core.

Used by REST (Step 6), MCP (Step 8), and the Genie agent (Step 9) so every
guardrail lives in exactly one place (Lecture 07: tool design is security).
The LLM never touches this module; all filters here are deterministic code.

Errors raise CommerceError with a stable `code` (ARCHITECTURE.md section 9);
the HTTP/MCP layers translate codes, they do not re-implement rules.
"""

import math

from psycopg.rows import dict_row

from twiggy_genie.database import get_connection

# --- design constants (ARCHITECTURE.md sections 4, 10) -----------------------
ETA_SPEED_KMH = 25  # assumption, stated in the README/architecture
MAX_QTY_PER_ITEM = 20

# City centres: medians of restaurant coordinates per city in the dataset.
CITY_CENTRES: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9619, 77.5959),
    "Chennai": (13.0630, 80.2668),
    "Delhi": (28.6227, 77.2159),
    "Hyderabad": (17.3818, 78.4581),
    "Mumbai": (19.0527, 72.8712),
    "Pune": (18.5121, 73.8696),
}

# Restrictiveness ordering for diet merging (ARCHITECTURE.md section 8).
DIET_STRICTNESS = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}


class CommerceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --- pure helpers (unit-tested without a database) ----------------------------

def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r_earth = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r_earth * math.asin(min(1.0, math.sqrt(a)))


def travel_minutes(restaurant: dict, user: dict) -> int:
    lat, lng = user_location(user)
    km = haversine_km(restaurant["lat"], restaurant["lng"], lat, lng)
    return math.ceil(km / ETA_SPEED_KMH * 60)


def user_location(user: dict) -> tuple[float, float]:
    if user.get("lat") is not None and user.get("lng") is not None:
        return float(user["lat"]), float(user["lng"])
    centre = CITY_CENTRES.get(user.get("city") or "")
    if centre is None:
        raise CommerceError("LOCATION_UNKNOWN", "User location/city is not known for ETA.")
    return centre


def dish_eta_minutes(dish: dict, restaurant: dict, user: dict) -> int:
    return int(dish["prep_minutes"]) + travel_minutes(restaurant, user)


def passes_diet(dish: dict, diet: str) -> bool:
    veg_type = dish["veg_type"]
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return veg_type in ("veg", "egg")
    if diet == "veg":
        return veg_type == "veg"
    if diet == "jain":
        return veg_type == "veg" and bool(dish["jain_friendly"])
    return False


def allergen_conflict(dish: dict, user_allergens: list[str]) -> bool:
    dish_allergens = {a.lower() for a in (dish.get("allergens") or [])}
    user_set = {a.lower() for a in (user_allergens or [])}
    return bool(dish_allergens & user_set)


def exclusion_reason(dish: dict, user: dict) -> str | None:
    """Why a dish is not orderable for this user, or None if it is safe."""
    if not passes_diet(dish, user["diet"]):
        return "DIET_CONFLICT"
    if allergen_conflict(dish, user.get("allergens") or []):
        return "ALLERGEN_CONFLICT"
    return None


def spice_filter_for(text: str | None) -> tuple[int, int]:
    """Map a spice word to a (min, max) spice_level range (ARCHITECTURE.md section 10)."""
    t = (text or "").strip().lower()
    if t in ("", "any"):
        return (0, 5)
    if "very spicy" in t or "extra spicy" in t or "extra hot" in t:
        return (5, 5)
    if "spicy" in t or "hot" in t:
        return (4, 5)
    if "bland" in t or "no spice" in t or "not spicy" in t:
        return (0, 1)
    if "mild" in t:
        return (1, 2)
    if "medium" in t:
        return (3, 3)
    return (0, 5)


def rank_score(dish: dict, restaurant: dict, user: dict, query: str | None) -> float:
    """Deterministic ranking (DishRankingStrategy): name, rating, ETA, price."""
    score = 0.0
    name = dish["name"].lower()
    if query:
        q = query.lower()
        tokens = [tok for tok in q.replace("-", " ").split() if tok]
        if q in name:
            score += 50
        score += 10 * sum(1 for tok in tokens if tok in name)
    score += 5 * float(dish.get("rating") or 0)
    score -= 0.05 * dish_eta_minutes(dish, restaurant, user)
    score -= float(dish["price"]) / 1000.0
    return score


# --- database-backed operations ------------------------------------------------

def _fetch_restaurants(
    user: dict, cuisine: str | None, min_rating: float | None, max_price_band: int | None
) -> list[dict]:
    sql = "SELECT * FROM restaurants WHERE city = %s AND is_open = TRUE"
    params: list = [user["city"]]
    if cuisine:
        sql += " AND LOWER(cuisine) = LOWER(%s)"
        params.append(cuisine)
    if min_rating is not None:
        sql += " AND rating >= %s"
        params.append(min_rating)
    if max_price_band is not None:
        sql += " AND price_band <= %s"
        params.append(max_price_band)
    sql += " ORDER BY rating DESC, id"
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def search_restaurants(
    user: dict,
    cuisine: str | None = None,
    min_rating: float | None = None,
    max_price_band: int | None = None,
) -> list[dict]:
    """Open restaurants in the user's city (closed ones can never be ordered from)."""
    results = []
    for r in _fetch_restaurants(user, cuisine, min_rating, max_price_band):
        km = haversine_km(r["lat"], r["lng"], *user_location(user))
        results.append({**r, "distance_km": round(km, 2), "travel_minutes": travel_minutes(r, user)})
    return results


def get_menu(
    user: dict,
    restaurant_id: str,
    min_spice: int = 0,
    max_spice: int = 5,
    search: str | None = None,
) -> dict:
    """Safe dishes (orderable) plus a filtered_out summary with reasons.

    filtered_out entries let the agent distinguish "does not exist" from
    "exists but unsafe" — the basis of refuse-or-alternative (ARCHITECTURE.md §7/§8).
    """
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM restaurants WHERE id = %s", (restaurant_id,))
            restaurant = cur.fetchone()
            if restaurant is None or restaurant["city"] != user.get("city"):
                raise CommerceError("RESTAURANT_NOT_FOUND", "Restaurant not found.")
            cur.execute("SELECT * FROM dishes WHERE restaurant_id = %s ORDER BY id", (restaurant_id,))
            all_dishes = cur.fetchall()

    safe, filtered = [], []
    for dish in all_dishes:
        reason = exclusion_reason(dish, user)
        if reason is None and not (min_spice <= dish["spice_level"] <= max_spice):
            reason = "SPICE_FILTER"
        if reason is None and search and search.lower() not in dish["name"].lower():
            continue  # plain text search narrowing is silent, not a guardrail exclusion
        entry = {**dish, "eta_minutes": dish_eta_minutes(dish, restaurant, user)}
        if reason is None:
            safe.append(entry)
        else:
            filtered.append({"dish_id": dish["id"], "name": dish["name"], "reason": reason})
    return {"restaurant": restaurant, "dishes": safe, "filtered_out": filtered}


def search_dishes(
    user: dict,
    query: str | None = None,
    cuisine: str | None = None,
    min_spice: int = 0,
    max_spice: int = 5,
    max_price: int | None = None,
    max_eta_minutes: int | None = None,
    limit: int = 10,
) -> list[dict]:
    """Safe dishes across open restaurants in the user's city, ranked."""
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT d.*, r.name AS restaurant_name, r.city AS restaurant_city, "
                "r.lat AS r_lat, r.lng AS r_lng, r.cuisine AS r_cuisine "
                "FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
                "WHERE r.city = %s AND r.is_open = TRUE",
                (user["city"],),
            )
            rows = cur.fetchall()

    results = []
    for row in rows:
        if exclusion_reason(row, user) is not None:
            continue
        if cuisine and (row["r_cuisine"] or "").lower() != cuisine.lower():
            continue
        if not (min_spice <= row["spice_level"] <= max_spice):
            continue
        if max_price is not None and row["price"] > max_price:
            continue
        if query:
            # Token match with light stemming: "paneer biryanis" must find
            # "Paneer Biryani" (dataset intent 5), so compare per-token
            # substrings after stripping a trailing plural 's'.
            name_low = row["name"].lower()
            tokens = [t.strip(".,") for t in query.lower().split() if t.strip(".,")]
            def _stem(tok: str) -> str:
                return tok[:-1] if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss") else tok
            if not all(_stem(tok) in name_low for tok in tokens):
                continue
        restaurant = {"lat": row["r_lat"], "lng": row["r_lng"]}
        eta = dish_eta_minutes(row, restaurant, user)
        if max_eta_minutes is not None and eta > max_eta_minutes:
            continue
        results.append({
            **row,
            "eta_minutes": eta,
            "travel_minutes": travel_minutes(restaurant, user),
            "score": round(rank_score(row, restaurant, user, query), 3),
        })
    results.sort(key=lambda d: (-d["score"], d["eta_minutes"], d["price"], d["id"]))
    return results[:limit]


# --- cart -----------------------------------------------------------------------

def _get_or_create_active_cart(cur, user_id: int) -> dict:
    cur.execute(
        "SELECT * FROM carts WHERE user_id = %s AND status = 'ACTIVE'", (user_id,)
    )
    cart = cur.fetchone()
    if cart is None:
        cur.execute(
            "INSERT INTO carts (user_id, restaurant_id) VALUES (%s, NULL) RETURNING *",
            (user_id,),
        )
        cart = cur.fetchone()
    return cart


def _cart_view(cur, user: dict, cart: dict) -> dict:
    cur.execute(
        """
        SELECT ci.dish_id, ci.quantity, ci.unit_price, d.name, d.veg_type,
               d.jain_friendly, d.allergens, d.price, d.prep_minutes, r.id AS restaurant_id,
               r.city AS restaurant_city, r.lat AS r_lat, r.lng AS r_lng,
               r.is_open AS restaurant_open
        FROM cart_items ci
        JOIN dishes d ON d.id = ci.dish_id
        JOIN restaurants r ON r.id = d.restaurant_id
        WHERE ci.cart_id = %s ORDER BY ci.dish_id
        """,
        (cart["id"],),
    )
    items = []
    total = 0
    max_prep = 0
    travel = 0
    for row in cur.fetchall():
        line_total = row["quantity"] * row["unit_price"]
        total += line_total
        max_prep = max(max_prep, row["prep_minutes"])
        travel = travel_minutes({"lat": row["r_lat"], "lng": row["r_lng"]}, user)
        eligible = (
            exclusion_reason(row, user) is None
            and row["restaurant_open"]
            and row["restaurant_city"] == user.get("city")
        )
        items.append({
            "dish_id": row["dish_id"], "name": row["name"], "quantity": row["quantity"],
            "unit_price": row["unit_price"], "line_total": line_total,
            "eligible": eligible,
        })
    eta = (max_prep + travel) if items else 0
    return {"cart_id": cart["id"], "restaurant_id": cart["restaurant_id"],
            "items": items, "total": total, "eta_minutes": eta}


def get_cart(user: dict) -> dict:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cart = _get_or_create_active_cart(cur, user["id"])
            return _cart_view(cur, user, cart)


def add_to_cart(user: dict, dish_id: str, quantity: int = 1) -> dict:
    if not (1 <= quantity <= MAX_QTY_PER_ITEM):
        raise CommerceError("INVALID_QUANTITY", f"Quantity must be 1..{MAX_QTY_PER_ITEM}.")
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT d.*, r.city AS restaurant_city, r.is_open AS restaurant_open "
                "FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id WHERE d.id = %s",
                (dish_id,),
            )
            dish = cur.fetchone()
            if dish is None or dish["restaurant_city"] != user.get("city"):
                raise CommerceError("DISH_NOT_FOUND", "Dish not found.")
            if not dish["restaurant_open"]:
                raise CommerceError("RESTAURANT_CLOSED", "This restaurant is closed.")
            reason = exclusion_reason(dish, user)
            if reason == "DIET_CONFLICT":
                raise CommerceError("DIET_CONFLICT", "Dish does not fit the user's diet.")
            if reason == "ALLERGEN_CONFLICT":
                raise CommerceError("ALLERGEN_CONFLICT", "Dish contains a user allergen.")

            cart = _get_or_create_active_cart(cur, user["id"])
            if cart["restaurant_id"] is not None and cart["restaurant_id"] != dish["restaurant_id"]:
                raise CommerceError(
                    "CART_RESTAURANT_MISMATCH",
                    "Cart already has items from another restaurant; clear it first.",
                )
            if cart["restaurant_id"] is None:
                cur.execute("UPDATE carts SET restaurant_id = %s, updated_at = now() WHERE id = %s",
                            (dish["restaurant_id"], cart["id"]))
                cart = {**cart, "restaurant_id": dish["restaurant_id"]}
            cur.execute(
                """
                INSERT INTO cart_items (cart_id, dish_id, quantity, unit_price)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (cart_id, dish_id)
                DO UPDATE SET quantity = LEAST(cart_items.quantity + EXCLUDED.quantity, %s),
                              unit_price = EXCLUDED.unit_price
                RETURNING quantity
                """,
                (cart["id"], dish_id, quantity, dish["price"], MAX_QTY_PER_ITEM),
            )
            return _cart_view(cur, user, cart)


def update_cart_item(user: dict, dish_id: str, quantity: int) -> dict:
    if not (0 <= quantity <= MAX_QTY_PER_ITEM):
        raise CommerceError("INVALID_QUANTITY", f"Quantity must be 0..{MAX_QTY_PER_ITEM} (0 removes).")
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cart = _get_or_create_active_cart(cur, user["id"])
            if quantity == 0:
                cur.execute("DELETE FROM cart_items WHERE cart_id = %s AND dish_id = %s",
                            (cart["id"], dish_id))
            else:
                cur.execute(
                    "UPDATE cart_items SET quantity = %s WHERE cart_id = %s AND dish_id = %s RETURNING dish_id",
                    (quantity, cart["id"], dish_id),
                )
                if cur.fetchone() is None:
                    raise CommerceError("ITEM_NOT_FOUND", "Item is not in the cart.")
            # Cart restaurant is cleared when the last item leaves.
            cur.execute("SELECT count(*) AS n FROM cart_items WHERE cart_id = %s", (cart["id"],))
            if cur.fetchone()["n"] == 0:
                cur.execute("UPDATE carts SET restaurant_id = NULL, updated_at = now() WHERE id = %s",
                            (cart["id"],))
                cart = {**cart, "restaurant_id": None}
            return _cart_view(cur, user, cart)


def remove_cart_item(user: dict, dish_id: str) -> dict:
    return update_cart_item(user, dish_id, 0)
