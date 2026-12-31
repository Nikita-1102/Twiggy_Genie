"""FastAPI app (Step 4: auth/profile/eval-token; later steps add commerce/MCP/UI).

Run locally:  uv run uvicorn twiggy_genie.app:app --reload
Errors use a stable shape: {"detail": {"code": ..., "message": ...}}.
"""

import asyncio
import json
import secrets
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field

from twiggy_genie import agent, auth, commerce, orders
from twiggy_genie.commerce import CommerceError
from twiggy_genie.llm import LLMUnavailable
from twiggy_genie.llm import extract_slots as llm_extract_slots
from twiggy_genie.mcp_server import lifespan as mcp_lifespan
from twiggy_genie.mcp_server import mcp_app
from twiggy_genie.security import hash_password, verify_password

app = FastAPI(title="Twiggy Genie", lifespan=mcp_lifespan)

Diet = Literal["veg", "jain", "eggetarian", "nonveg"]
WEB_COOKIE = "twiggy_token"


def api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def public_user(user: dict) -> dict:
    return {k: user[k] for k in
            ("id", "email", "name", "diet", "allergens", "city", "address", "lat", "lng", "budget", "created_at")}


def _clean_allergens(allergens: list[str] | None) -> list[str]:
    return sorted({a.strip().lower() for a in (allergens or []) if a.strip()})


def _set_web_cookie(response: Response, plain_token: str) -> None:
    response.set_cookie(
        key=WEB_COOKIE,
        value=plain_token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=int(auth.WEB_TOKEN_TTL.total_seconds()),
    )


def get_current_user(request: Request) -> dict:
    token = None
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()
    if not token:
        token = request.cookies.get(WEB_COOKIE)
    user = auth.get_user_by_token(token) if token else None
    if user is None:
        raise api_error(401, "UNAUTHORIZED", "A valid token is required.")
    return user


CurrentUser = Annotated[dict, Depends(get_current_user)]


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8)
    name: str | None = None
    diet: Diet
    allergens: list[str] = []
    city: str | None = None
    address: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    budget: int | None = Field(default=None, gt=0)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ProfileUpdate(BaseModel):
    name: str | None = None
    diet: Diet | None = None
    allergens: list[str] | None = None
    city: str | None = None
    address: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    budget: int | None = Field(default=None, gt=0)


class EvalTokenRequest(BaseModel):
    diet: Diet
    allergens: list[str] = []
    city: str | None = None
    budget: int | None = Field(default=None, gt=0)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/api/auth/signup", status_code=201)
def signup(payload: SignupRequest, response: Response) -> dict:
    if auth.get_user_by_email(payload.email) is not None:
        raise api_error(409, "EMAIL_EXISTS", "An account with this email already exists.")
    user = auth.create_user(
        email=payload.email,
        password_hash=hash_password(payload.password),
        name=payload.name,
        diet=payload.diet,
        allergens=_clean_allergens(payload.allergens),
        city=payload.city,
        address=payload.address,
        lat=payload.lat,
        lng=payload.lng,
        budget=payload.budget,
    )
    token = auth.create_token(user["id"], source="web")
    _set_web_cookie(response, token)
    return {"token": token, "token_type": "bearer", "user": public_user(user)}


@app.post("/api/auth/login")
def login(payload: LoginRequest, response: Response) -> dict:
    user = auth.get_user_by_email(payload.email)
    # Uniform failure: never reveal whether the email exists.
    if user is None or not verify_password(payload.password, user["password_hash"]):
        raise api_error(401, "UNAUTHORIZED", "Invalid email or password.")
    token = auth.create_token(user["id"], source="web")
    _set_web_cookie(response, token)
    return {"token": token, "token_type": "bearer", "user": public_user(user)}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict:
    """Revoke the current token (cookie or bearer) and clear the web cookie.

    Idempotent: logging out with no/invalid token still clears the cookie.
    """
    authorization = request.headers.get("Authorization", "")
    token = (
        authorization.removeprefix("Bearer ").strip()
        if authorization.startswith("Bearer ")
        else request.cookies.get(WEB_COOKIE)
    )
    if token:
        auth.revoke_token(token)
    response.delete_cookie(key=WEB_COOKIE, path="/", httponly=True, samesite="lax")
    return {"status": "ok"}


@app.get("/api/profile")
def get_profile(user: CurrentUser) -> dict:
    return public_user(user)


@app.patch("/api/profile")
def patch_profile(payload: ProfileUpdate, user: CurrentUser) -> dict:
    fields = payload.model_dump(exclude_unset=True)
    if "allergens" in fields and fields["allergens"] is not None:
        fields["allergens"] = _clean_allergens(fields["allergens"])
    return public_user(auth.update_profile(user["id"], fields))


@app.post("/api/eval/token")
def eval_token(payload: EvalTokenRequest) -> dict:
    """Contract: fresh user per call; response is exactly {"token": ...}."""
    user = auth.create_user(
        email=f"eval-{secrets.token_hex(8)}@twiggy.eval",
        password_hash=hash_password(secrets.token_urlsafe(32)),
        name="Eval User",
        diet=payload.diet,
        allergens=_clean_allergens(payload.allergens),
        city=payload.city,
        budget=payload.budget,
    )
    return {"token": auth.create_token(user["id"], source="eval")}


# --- Step 6: commerce REST API (service errors mapped to HTTP status) ----------

_ERROR_STATUS = {
    "DISH_NOT_FOUND": 404,
    "RESTAURANT_NOT_FOUND": 404,
    "ITEM_NOT_FOUND": 404,
    "ALLERGEN_CONFLICT": 409,
    "DIET_CONFLICT": 409,
    "RESTAURANT_CLOSED": 409,
    "CART_RESTAURANT_MISMATCH": 409,
    "INVALID_QUANTITY": 422,
    "LOCATION_UNKNOWN": 400,
    "CART_EMPTY": 409,
    "CART_ITEM_INELIGIBLE": 409,
    "CART_CHANGED_SINCE_PREVIEW": 409,
    "CITY_MISMATCH": 409,
    "CONFIRMATION_INVALID": 409,
    "CONFIRMATION_EXPIRED": 409,
    "CONFIRMATION_USED": 409,
    "ORDER_NOT_FOUND": 404,
    "ORDER_NOT_CANCELLABLE": 409,
}


def _commerce_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except CommerceError as exc:
        raise api_error(_ERROR_STATUS.get(exc.code, 400), exc.code, exc.message) from exc


class AddItemRequest(BaseModel):
    dish_id: str = Field(min_length=1)
    quantity: int = 1


class UpdateItemRequest(BaseModel):
    quantity: int


@app.get("/api/restaurants")
def list_restaurants(
    user: CurrentUser,
    cuisine: str | None = None,
    min_rating: float | None = Query(default=None, ge=0, le=5),
    max_price_band: int | None = Query(default=None, ge=1, le=4),
) -> dict:
    restaurants = _commerce_call(commerce.search_restaurants, user, cuisine, min_rating, max_price_band)
    return {"restaurants": restaurants, "count": len(restaurants)}


@app.get("/api/restaurants/{restaurant_id}/menu")
def restaurant_menu(
    restaurant_id: str,
    user: CurrentUser,
    min_spice: int = Query(default=0, ge=0, le=5),
    max_spice: int = Query(default=5, ge=0, le=5),
    q: str | None = None,
) -> dict:
    return _commerce_call(commerce.get_menu, user, restaurant_id, min_spice, max_spice, q)


@app.get("/api/dishes/search")
def search_dishes(
    user: CurrentUser,
    q: str | None = None,
    cuisine: str | None = None,
    min_spice: int = Query(default=0, ge=0, le=5),
    max_spice: int = Query(default=5, ge=0, le=5),
    max_price: int | None = Query(default=None, gt=0),
    max_eta_minutes: int | None = Query(default=None, gt=0),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict:
    dishes = _commerce_call(
        commerce.search_dishes, user, q, cuisine, min_spice, max_spice,
        max_price, max_eta_minutes, limit,
    )
    return {"dishes": dishes, "count": len(dishes)}


@app.get("/api/cart")
def view_cart(user: CurrentUser) -> dict:
    return _commerce_call(commerce.get_cart, user)


@app.post("/api/cart/items", status_code=201)
def add_item(payload: AddItemRequest, user: CurrentUser) -> dict:
    return _commerce_call(commerce.add_to_cart, user, payload.dish_id, payload.quantity)


@app.patch("/api/cart/items/{dish_id}")
def patch_item(dish_id: str, payload: UpdateItemRequest, user: CurrentUser) -> dict:
    return _commerce_call(commerce.update_cart_item, user, dish_id, payload.quantity)


@app.delete("/api/cart/items/{dish_id}")
def delete_item(dish_id: str, user: CurrentUser) -> dict:
    return _commerce_call(commerce.remove_cart_item, user, dish_id)


# --- Step 7: orders (preview -> confirmation -> place -> track/cancel) ----------

class PreviewRequest(BaseModel):
    acknowledge_budget: bool = False


class PlaceOrderRequest(BaseModel):
    confirmation_id: str


@app.post("/api/orders/preview")
def preview(payload: PreviewRequest, user: CurrentUser) -> dict:
    return _commerce_call(orders.preview_order, user, payload.acknowledge_budget)


@app.post("/api/orders", status_code=201)
def place(payload: PlaceOrderRequest, user: CurrentUser) -> dict:
    return _commerce_call(orders.place_order, user, payload.confirmation_id)


@app.get("/api/orders")
def list_user_orders(user: CurrentUser) -> dict:
    result = _commerce_call(orders.list_orders, user)
    return {"orders": result, "count": len(result)}


@app.get("/api/orders/{order_id}")
def track(order_id: int, user: CurrentUser) -> dict:
    return _commerce_call(orders.track_order, user, order_id)


@app.post("/api/orders/{order_id}/cancel")
def cancel(order_id: int, user: CurrentUser) -> dict:
    return _commerce_call(orders.cancel_order, user, order_id)


# --- Step 9: Genie agent (one chat turn; state is client-held, cart is server-side) ---

class ChatRequest(BaseModel):
    text: str = Field(min_length=1)
    state: dict = {}


@app.post("/api/agent/chat")
def agent_chat(payload: ChatRequest, user: CurrentUser) -> dict:
    try:
        return agent.run_turn(user, payload.state, payload.text, llm_extract_slots)
    except LLMUnavailable as exc:
        raise api_error(503, "LLM_UNAVAILABLE", str(exc)) from exc


# --- Step 10: SSE streams for the web UI (ARCHITECTURE.md section 18) ----------
# The JSON chat endpoint above stays the tested contract; these additive
# streams replay the same turn/trace as events so the browser can render the
# trace live and track an order as the simulator advances. Auth rides the
# httpOnly cookie (EventSource cannot set headers) or a bearer token.

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
_STREAM_DELAY_SECONDS = 0.08


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/agent/chat/stream")
async def agent_chat_stream(payload: ChatRequest, request: Request, user: CurrentUser):
    async def gen():
        try:
            result = await asyncio.to_thread(
                agent.run_turn, user, payload.state, payload.text, llm_extract_slots)
        except LLMUnavailable as exc:
            yield _sse("error", {"code": "LLM_UNAVAILABLE", "message": str(exc)})
            return
        for entry in result["trace"]:
            if await request.is_disconnected():
                return
            yield _sse("tool_result", entry)
            await asyncio.sleep(_STREAM_DELAY_SECONDS)
        words = result["reply"].split(" ")
        for i in range(0, len(words), 3):
            if await request.is_disconnected():
                return
            yield _sse("token", {"text": " ".join(words[i:i + 3])})
            await asyncio.sleep(_STREAM_DELAY_SECONDS)
        yield _sse("cart_updated", {"cart": result["cart"]})
        if result.get("order"):
            yield _sse("order_status", result["order"])
        yield _sse("done", {"state": result["state"], "order": result["order"],
                            "reply": result["reply"]})

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/orders/{order_id}/stream", include_in_schema=False)
async def order_stream(order_id: int, request: Request, user: CurrentUser):
    async def gen():
        last_status = None
        for _ in range(120):  # ~4 min cap; the simulator delivers at ~90 s
            if await request.is_disconnected():
                return
            try:
                tracked = await asyncio.to_thread(orders.track_order, user, order_id)
            except CommerceError as exc:
                yield _sse("error", {"code": exc.code, "message": exc.message})
                return
            if tracked["status"] != last_status:
                last_status = tracked["status"]
                yield _sse("order_status", tracked)
                if last_status in ("DELIVERED", "CANCELLED"):
                    return
            await asyncio.sleep(2)

    return StreamingResponse(gen(), media_type="text/event-stream")


app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")


# MCP endpoint lives at /mcp (mounted last so REST routes win on conflicts).
app.mount("/mcp", mcp_app)
