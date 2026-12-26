"""FastAPI app (Step 4: auth/profile/eval-token; later steps add commerce/MCP/UI).

Run locally:  uv run uvicorn twiggy_genie.app:app --reload
Errors use a stable shape: {"detail": {"code": ..., "message": ...}}.
"""

import secrets
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field

from twiggy_genie import auth
from twiggy_genie.security import hash_password, verify_password

app = FastAPI(title="Twiggy Genie")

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
