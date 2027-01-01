"""Auth service: users and tokens against Postgres (Step 4).

Identity always travels with the token: callers (REST, MCP, web) resolve the
user from the token server-side — user_id is never accepted from request
bodies (Lecture 07 trusted identity).
"""

from datetime import timedelta

from psycopg.rows import dict_row

from twiggy_genie.database import get_connection
from twiggy_genie.security import hash_token, new_token

WEB_TOKEN_TTL = timedelta(days=7)
EVAL_TOKEN_TTL = timedelta(hours=24)

PROFILE_FIELDS = ("name", "diet", "allergens", "city", "address", "lat", "lng", "budget")


def create_user(
    *,
    email: str,
    password_hash: str,
    name: str | None = None,
    diet: str,
    allergens: list[str] | None = None,
    city: str | None = None,
    address: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    budget: int | None = None,
) -> dict:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                INSERT INTO users (email, password_hash, name, diet, allergens, city, address, lat, lng, budget)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, email, name, diet, allergens, city, address, lat, lng, budget, created_at
                """,
                (email, password_hash, name, diet, allergens or [], city, address, lat, lng, budget),
            )
            return cur.fetchone()


def get_user_by_email(email: str) -> dict | None:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id, email, password_hash, name, diet, allergens, city, address, lat, lng, budget, created_at "
                "FROM users WHERE email = %s",
                (email,),
            )
            return cur.fetchone()


def create_token(user_id: int, source: str) -> str:
    """Create a token, store only its hash, return the plain token once."""
    plain, token_hash = new_token()
    ttl = EVAL_TOKEN_TTL if source == "eval" else WEB_TOKEN_TTL
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO auth_tokens (user_id, token_hash, source, expires_at) "
            "VALUES (%s, %s, %s, now() + %s)",
            (user_id, token_hash, source, ttl),
        )
    return plain


def get_user_by_token(plain_token: str) -> dict | None:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT u.id, u.email, u.name, u.diet, u.allergens, u.city, u.address, u.lat, u.lng, u.budget, u.created_at
                FROM auth_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = %s AND t.expires_at > now()
                """,
                (hash_token(plain_token),),
            )
            return cur.fetchone()


def revoke_token(plain_token: str | None) -> bool:
    """Delete the stored token row so the token stops working everywhere."""
    if not plain_token:
        return False
    with get_connection() as conn:
        cur = conn.execute(
            "DELETE FROM auth_tokens WHERE token_hash = %s",
            (hash_token(plain_token),),
        )
        return cur.rowcount > 0


def update_profile(user_id: int, fields: dict) -> dict:
    """Apply only whitelisted profile fields (values always parameterised).

    A REAL city change also clears the active cart and resets lat/lng
    (unless explicitly supplied): a cart from the old city would otherwise
    block every new-city add with CART_RESTAURANT_MISMATCH and show absurd
    cross-city ETAs. Saving with the same city keeps the cart untouched.
    """
    updates = {k: v for k, v in fields.items() if k in PROFILE_FIELDS}
    if not updates:
        return _get_user_by_id(user_id)
    assignments = ", ".join(f"{col} = %s" for col in updates)
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT city FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            city_changed = (
                row is not None and "city" in updates
                and updates["city"] is not None and updates["city"] != row["city"]
            )
            if city_changed:
                for coord in ("lat", "lng"):
                    if coord not in updates:
                        updates[coord] = None
                assignments = ", ".join(f"{col} = %s" for col in updates)
                cur.execute(
                    "SELECT id FROM carts WHERE user_id = %s AND status = 'ACTIVE'",
                    (user_id,),
                )
                cart = cur.fetchone()
                if cart is not None:
                    cur.execute("DELETE FROM cart_items WHERE cart_id = %s", (cart["id"],))
                    cur.execute(
                        "UPDATE carts SET restaurant_id = NULL, updated_at = now() WHERE id = %s",
                        (cart["id"],),
                    )
            cur.execute(
                f"UPDATE users SET {assignments} WHERE id = %s "
                "RETURNING id, email, name, diet, allergens, city, address, lat, lng, budget, created_at",
                (*updates.values(), user_id),
            )
            return cur.fetchone()


def _get_user_by_id(user_id: int) -> dict:
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id, email, name, diet, allergens, city, address, lat, lng, budget, created_at "
                "FROM users WHERE id = %s",
                (user_id,),
            )
            return cur.fetchone()
