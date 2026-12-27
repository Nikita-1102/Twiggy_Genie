"""Orders service (Step 7): preview -> confirmation -> place -> track/cancel.

The confirmation flow is the security core (ARCHITECTURE.md section 7):
preview_order snapshots the cart into a single-use, expiring confirmation;
place_order consumes it atomically and re-validates everything against the
current profile. A changed cart, an expired/replayed confirmation, or a
profile that now forbids an item all fail closed.
"""

import hashlib
import uuid
from datetime import datetime, timezone

from psycopg.rows import dict_row

from twiggy_genie import commerce, simulator
from twiggy_genie.commerce import CommerceError
from twiggy_genie.database import get_connection

CONFIRMATION_TTL_MINUTES = 5  # design choice (ARCHITECTURE.md section 4)
BUDGET_RECONFIRM_LIMIT = 2000  # brief rule M5: ask again above Rs 2000


def _cart_snapshot(cur, cart_id: int) -> list[dict]:
    cur.execute(
        """
        SELECT ci.dish_id, d.name, ci.quantity, ci.unit_price, d.prep_minutes,
               d.veg_type, d.allergens, d.jain_friendly
        FROM cart_items ci JOIN dishes d ON d.id = ci.dish_id
        WHERE ci.cart_id = %s ORDER BY ci.dish_id
        """,
        (cart_id,),
    )
    return cur.fetchall()


def _cart_hash(user_id: int, restaurant_id: str, items: list[dict], total: int) -> str:
    canonical = ";".join(f"{i['dish_id']}:{i['quantity']}:{i['unit_price']}" for i in items)
    payload = f"{user_id}|{restaurant_id}|{canonical}|{total}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _active_cart(cur, user_id: int, *, for_update: bool = False) -> dict | None:
    sql = "SELECT * FROM carts WHERE user_id = %s AND status = 'ACTIVE'"
    if for_update:
        sql += " FOR UPDATE"
    cur.execute(sql, (user_id,))
    return cur.fetchone()


def _order_eta(items: list[dict], restaurant: dict, user: dict) -> int:
    return max(i["prep_minutes"] for i in items) + commerce.travel_minutes(restaurant, user)


def preview_order(user: dict, acknowledge_budget: bool = False) -> dict:
    """Snapshot the active cart into a confirmation (or ask about budget first)."""
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            # Lock the cart so simultaneous preview requests cannot mint two
            # different confirmations for the same cart (double-order race).
            cart = _active_cart(cur, user["id"], for_update=True)
            if cart is None or cart["restaurant_id"] is None:
                raise CommerceError("CART_EMPTY", "Cart is empty; add items before preview.")
            items = _cart_snapshot(cur, cart["id"])
            if not items:
                raise CommerceError("CART_EMPTY", "Cart is empty; add items before preview.")
            # Re-check eligibility against the CURRENT profile (it may have changed).
            ineligible = [i["dish_id"] for i in items if commerce.exclusion_reason(i, user) is not None]
            if ineligible:
                raise CommerceError(
                    "CART_ITEM_INELIGIBLE",
                    f"Items no longer fit the current profile: {', '.join(ineligible)}",
                )
            cur.execute("SELECT * FROM restaurants WHERE id = %s", (cart["restaurant_id"],))
            restaurant = cur.fetchone()
            if not restaurant["is_open"]:
                raise CommerceError("RESTAURANT_CLOSED", "This restaurant is closed.")
            if restaurant["city"] != user.get("city"):
                raise CommerceError("CITY_MISMATCH", "Restaurant is in a different city than your delivery city.")

            total = sum(i["quantity"] * i["unit_price"] for i in items)
            eta = _order_eta(items, restaurant, user)
            over_budget = total > BUDGET_RECONFIRM_LIMIT or (
                user.get("budget") is not None and total > user["budget"]
            )
            if over_budget and not acknowledge_budget:
                return {
                    "requires_reconfirmation": True,
                    "total": total,
                    "eta_minutes": eta,
                    "message": "Total is above the budget limit; please confirm again before ordering.",
                }

            cart_hash = _cart_hash(user["id"], cart["restaurant_id"], items, total)
            cur.execute(
                "SELECT id, expires_at FROM confirmations WHERE cart_id = %s AND cart_hash = %s "
                "AND used_at IS NULL AND expires_at > now() ORDER BY created_at DESC LIMIT 1",
                (cart["id"], cart_hash),
            )
            existing = cur.fetchone()
            if existing is not None:
                confirmation_id = existing["id"]
                expires_at = existing["expires_at"]
            else:
                confirmation_id = str(uuid.uuid4())
                cur.execute(
                    """
                    INSERT INTO confirmations (id, user_id, cart_id, cart_hash, total, expires_at)
                    VALUES (%s, %s, %s, %s, %s, now() + (%s || ' minutes')::interval)
                    RETURNING expires_at
                    """,
                    (confirmation_id, user["id"], cart["id"], cart_hash,
                     total, CONFIRMATION_TTL_MINUTES),
                )
                expires_at = cur.fetchone()["expires_at"]
            return {
                "requires_reconfirmation": False,
                "confirmation_id": confirmation_id,
                "total": total,
                "eta_minutes": eta,
                "restaurant_id": cart["restaurant_id"],
                "items": items,
                "expires_at": expires_at.isoformat(),
            }


def place_order(user: dict, confirmation_id: str) -> dict:
    """Consume a confirmation atomically and create the order."""
    try:
        conf_uuid = uuid.UUID(str(confirmation_id))
    except (ValueError, AttributeError):
        raise CommerceError("CONFIRMATION_INVALID", "Confirmation is invalid.") from None

    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM confirmations WHERE id = %s", (conf_uuid,))
            conf = cur.fetchone()
            if conf is None or conf["user_id"] != user["id"]:
                raise CommerceError("CONFIRMATION_INVALID", "Confirmation is invalid.")
            if conf["used_at"] is not None:
                raise CommerceError("CONFIRMATION_USED", "Confirmation was already used.")
            if conf["expires_at"] <= datetime.now(timezone.utc):
                raise CommerceError("CONFIRMATION_EXPIRED", "Confirmation has expired; preview again.")

            cart = _active_cart(cur, user["id"])
            if cart is None or cart["id"] != conf["cart_id"]:
                raise CommerceError("CART_CHANGED_SINCE_PREVIEW", "Cart changed since preview.")
            items = _cart_snapshot(cur, cart["id"])
            total = sum(i["quantity"] * i["unit_price"] for i in items)
            if _cart_hash(user["id"], cart["restaurant_id"], items, total) != conf["cart_hash"]:
                raise CommerceError("CART_CHANGED_SINCE_PREVIEW", "Cart changed since preview.")

            # Re-validate against the current profile and restaurant state.
            for item in items:
                reason = commerce.exclusion_reason(item, user)
                if reason == "DIET_CONFLICT":
                    raise CommerceError("DIET_CONFLICT", "An item no longer fits the user's diet.")
                if reason == "ALLERGEN_CONFLICT":
                    raise CommerceError("ALLERGEN_CONFLICT", "An item now conflicts with an allergen.")
            cur.execute("SELECT * FROM restaurants WHERE id = %s", (cart["restaurant_id"],))
            restaurant = cur.fetchone()
            if not restaurant["is_open"]:
                raise CommerceError("RESTAURANT_CLOSED", "This restaurant is closed.")
            if restaurant["city"] != user.get("city"):
                raise CommerceError("CITY_MISMATCH", "Restaurant is in a different city than your delivery city.")

            # Atomic single-use consume: only one placement can win this UPDATE.
            cur.execute(
                "UPDATE confirmations SET used_at = now() "
                "WHERE id = %s AND user_id = %s AND used_at IS NULL AND expires_at > now() RETURNING id",
                (conf_uuid, user["id"]),
            )
            if cur.fetchone() is None:
                raise CommerceError("CONFIRMATION_INVALID", "Confirmation is invalid.")

            snapshot = [
                {"dish_id": i["dish_id"], "name": i["name"],
                 "quantity": i["quantity"], "unit_price": i["unit_price"]}
                for i in items
            ]
            cur.execute(
                """
                INSERT INTO orders (user_id, restaurant_id, confirmation_id, status, items, total, delivery_address, eta_minutes)
                VALUES (%s, %s, %s, 'PLACED', %s, %s, %s, %s)
                RETURNING id, status, placed_at
                """,
                (user["id"], cart["restaurant_id"], conf_uuid, _json(snapshot), total,
                 user.get("address"), _order_eta(items, restaurant, user)),
            )
            order = cur.fetchone()
            cur.execute(
                "INSERT INTO order_events (order_id, status) VALUES (%s, 'PLACED') "
                "ON CONFLICT (order_id, status) DO NOTHING",
                (order["id"],),
            )
            cur.execute("UPDATE carts SET status = 'CONVERTED', updated_at = now() WHERE id = %s",
                        (cart["id"],))
            return {
                "id": order["id"], "status": order["status"], "total": total,
                "restaurant_id": cart["restaurant_id"], "items": snapshot,
                "eta_minutes": _order_eta(items, restaurant, user),
                "placed_at": order["placed_at"].isoformat(),
            }


def _json(snapshot: list[dict]):
    import json
    return json.dumps(snapshot)


def _materialise(cur, order: dict) -> str:
    """Advance stored status to the derived one and write missing events."""
    derived = simulator.status_at(order["placed_at"], order["status"])
    for stage in simulator.stages_up_to(derived):
        cur.execute(
            "INSERT INTO order_events (order_id, status) VALUES (%s, %s) "
            "ON CONFLICT (order_id, status) DO NOTHING",
            (order["id"], stage),
        )
    if derived != order["status"] and order["status"] != "CANCELLED":
        cur.execute("UPDATE orders SET status = %s WHERE id = %s", (derived, order["id"]))
    return derived


def _fetch_own_order(cur, user: dict, order_id: int) -> dict:
    cur.execute("SELECT * FROM orders WHERE id = %s AND user_id = %s", (order_id, user["id"]))
    order = cur.fetchone()
    if order is None:
        raise CommerceError("ORDER_NOT_FOUND", "Order not found.")
    return order


def track_order(user: dict, order_id: int) -> dict:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            order = _fetch_own_order(cur, user, order_id)
            status = _materialise(cur, order)
            cur.execute("SELECT status, at FROM order_events WHERE order_id = %s ORDER BY at, id",
                        (order_id,))
            events = [{"status": e["status"], "at": e["at"].isoformat()} for e in cur.fetchall()]
            return {
                "id": order["id"], "status": status, "total": order["total"],
                "restaurant_id": order["restaurant_id"], "eta_minutes": order["eta_minutes"],
                "placed_at": order["placed_at"].isoformat(), "events": events,
            }


def list_orders(user: dict) -> list[dict]:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM orders WHERE user_id = %s ORDER BY placed_at DESC", (user["id"],))
            out = []
            for order in cur.fetchall():
                status = _materialise(cur, order)
                out.append({"id": order["id"], "status": status, "total": order["total"],
                            "restaurant_id": order["restaurant_id"],
                            "placed_at": order["placed_at"].isoformat()})
            return out


def last_order_items(user: dict) -> list[dict]:
    """Items of the user's most recent non-cancelled order ([] if none yet).

    Preference memory (Step 13): the agent's "my usual" repeats this combo.
    Items come back as the JSONB snapshot stored at place time
    ([{dish_id, name, quantity, unit_price}]).
    """
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM orders WHERE user_id = %s ORDER BY placed_at DESC", (user["id"],))
            for order in cur.fetchall():
                if _materialise(cur, order) == "CANCELLED":
                    continue
                items = order.get("items") or []
                if isinstance(items, str):
                    import json

                    items = json.loads(items)
                if items:
                    return [dict(i) for i in items]
            return []


def cancel_order(user: dict, order_id: int) -> dict:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            order = _fetch_own_order(cur, user, order_id)
            _materialise(cur, order)
            cur.execute("SELECT status FROM orders WHERE id = %s", (order_id,))
            current = cur.fetchone()["status"]
            if current not in ("PLACED", "ACCEPTED"):
                raise CommerceError("ORDER_NOT_CANCELLABLE", "Order can no longer be cancelled.")
            cur.execute(
                "UPDATE orders SET status = 'CANCELLED' WHERE id = %s AND status IN ('PLACED', 'ACCEPTED') "
                "RETURNING id",
                (order_id,),
            )
            if cur.fetchone() is None:
                raise CommerceError("ORDER_NOT_CANCELLABLE", "Order can no longer be cancelled.")
            cur.execute(
                "INSERT INTO order_events (order_id, status) VALUES (%s, 'CANCELLED') "
                "ON CONFLICT (order_id, status) DO NOTHING",
                (order_id,),
            )
            return {"id": order_id, "status": "CANCELLED", "total": order["total"]}
