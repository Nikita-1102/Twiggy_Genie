"""MCP server (Step 8): the same commerce/orders services behind 8 typed tools.

Auth model (Lecture 07 trusted identity): a bearer token identifies the user.
BearerAuthMiddleware rejects unauthenticated requests with 401 before the MCP
layer runs, and each tool re-resolves the user from the DB via the verified
token — identity never comes from tool arguments (there is no user_id argument).

Mounting (MCP Python SDK 2.x): the sub-app is built with
streamable_http_path="/" so mounting it at "/mcp" puts the endpoint exactly at
/mcp. A mounted sub-app's lifespan never runs, so app.py's lifespan must enter
mcp.session_manager.run() — see `lifespan` below (docs: run/asgi).
"""

from contextlib import asynccontextmanager
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from starlette.responses import JSONResponse

from twiggy_genie import auth, commerce, orders
from twiggy_genie.commerce import CommerceError

mcp = MCPServer(
    "Twiggy Genie",
    instructions=(
        "Order food from Twiggy. Always search_restaurants and get_menu first; "
        "only orderable dishes from get_menu may be added to cart. Show the cart, "
        "call preview_order, ask the user to confirm, then place_order with the "
        "confirmation_id. Never invent dishes, prices, or order status."
    ),
)


def _user_from_ctx(ctx: Context) -> dict:
    headers = ctx.headers or {}
    token = ""
    authorization = headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()
    if not token:
        for part in headers.get("cookie", "").split(";"):
            part = part.strip()
            if part.startswith("twiggy_token="):
                token = part.removeprefix("twiggy_token=")
                break
    user = auth.get_user_by_token(token) if token else None
    if user is None:
        raise ToolError("UNAUTHORIZED: A valid bearer token is required.")
    return user


def _call(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except CommerceError as exc:
        # ToolError (unlike a generic exception) keeps its message for the client
        # in SDK 2.x, so MCP callers see the stable error code and can react to it.
        raise ToolError(f"{exc.code}: {exc.message}") from exc


@mcp.tool()
def search_restaurants(
    ctx: Context,
    cuisine: str | None = None,
    min_rating: float | None = None,
    max_price_band: int | None = None,
) -> dict:
    """Search open restaurants in the user's city. Returns restaurants with distance and travel time."""
    user = _user_from_ctx(ctx)
    restaurants = _call(commerce.search_restaurants, user, cuisine, min_rating, max_price_band)
    return {"restaurants": restaurants, "count": len(restaurants)}


@mcp.tool()
def get_menu(
    ctx: Context,
    restaurant_id: str,
    min_spice: int = 0,
    max_spice: int = 5,
    search: str | None = None,
) -> dict:
    """Get a restaurant menu. dishes = orderable for this user; filtered_out explains exclusions by reason."""
    user = _user_from_ctx(ctx)
    return _call(commerce.get_menu, user, restaurant_id, min_spice, max_spice, search)


@mcp.tool()
def add_to_cart(ctx: Context, dish_id: str, quantity: int = 1) -> dict:
    """Add a dish (by dish_id) to the user's cart. Diet/allergen/closed/mismatch rules are enforced server-side."""
    user = _user_from_ctx(ctx)
    return _call(commerce.add_to_cart, user, dish_id, quantity)


@mcp.tool()
def view_cart(ctx: Context) -> dict:
    """View the user's cart: items, server-computed total, ETA, and per-item eligibility."""
    user = _user_from_ctx(ctx)
    return _call(commerce.get_cart, user)


@mcp.tool()
def preview_order(ctx: Context, acknowledge_budget: bool = False) -> dict:
    """Preview the order and create a single-use confirmation (5 min).

    If the total is above Rs 2000 or the user's budget and acknowledge_budget is
    false, returns requires_reconfirmation=true with no confirmation_id: ask the
    user first, then preview again with acknowledge_budget=true.
    """
    user = _user_from_ctx(ctx)
    return _call(orders.preview_order, user, acknowledge_budget)


@mcp.tool()
def place_order(ctx: Context, confirmation_id: str) -> dict:
    """Place the order using a confirmation_id from preview_order. Fails if invalid, expired, used, or the cart changed."""
    user = _user_from_ctx(ctx)
    return _call(orders.place_order, user, confirmation_id)


@mcp.tool()
def track_order(ctx: Context, order_id: int) -> dict:
    """Track an order owned by the user: current status, ETA, and status events."""
    user = _user_from_ctx(ctx)
    return _call(orders.track_order, user, order_id)


@mcp.tool()
def cancel_order(ctx: Context, order_id: int) -> dict:
    """Cancel an order that is still PLACED or ACCEPTED."""
    user = _user_from_ctx(ctx)
    return _call(orders.cancel_order, user, order_id)


class BearerAuthMiddleware:
    """Pure-ASGI gate for the MCP sub-app: 401 JSON unless the token resolves to a user."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        token = ""
        authorization = headers.get("authorization", "")
        if authorization.startswith("Bearer "):
            token = authorization.removeprefix("Bearer ").strip()
        if not token:
            for part in headers.get("cookie", "").split(";"):
                part = part.strip()
                if part.startswith("twiggy_token="):
                    token = part.removeprefix("twiggy_token=")
                    break
        user = auth.get_user_by_token(token) if token else None
        if user is None:
            response = JSONResponse(
                {"detail": {"code": "UNAUTHORIZED", "message": "A valid bearer token is required."}},
                status_code=401,
            )
            await response(scope, receive, send)
            return
        scope["user"] = user
        await self.app(scope, receive, send)


mcp_app = BearerAuthMiddleware(
    mcp.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True)
)


@asynccontextmanager
async def lifespan(app):
    """Host-app lifespan: a mounted MCP sub-app's own lifespan never runs."""
    async with mcp.session_manager.run():
        yield
