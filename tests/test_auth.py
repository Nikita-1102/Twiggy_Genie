"""Step 4 tests: auth, profile, eval-token contract (real Postgres via Docker)."""

import uuid

from fastapi.testclient import TestClient

from twiggy_genie.app import app
from twiggy_genie.database import get_connection

client = TestClient(app)


def test_health():
    assert client.get("/health").status_code == 200


def test_signup_login_profile_and_cookie():
    email = f"test-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/signup", json={
        "email": email, "password": "supersecret1", "name": "Test",
        "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500,
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["token"]
    assert body["user"]["email"] == email
    assert body["user"]["diet"] == "veg"
    assert "password_hash" not in body["user"]
    # httpOnly cookie set on signup (web session, ARCH §12/§18)
    assert "httponly" in r.headers.get("set-cookie", "").lower()

    me = client.get("/api/profile", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200 and me.json()["city"] == "Bengaluru"

    # Wrong password rejected uniformly; right password logs in.
    bad = client.post("/api/auth/login", json={"email": email, "password": "wrongwrong"})
    assert bad.status_code == 401
    ok = client.post("/api/auth/login", json={"email": email, "password": "supersecret1"})
    assert ok.status_code == 200 and ok.json()["token"]

    # Password stored as argon2 hash, never plaintext.
    with get_connection() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE email = %s", (email,)).fetchone()
    assert row[0].startswith("$argon2") and "supersecret1" not in row[0]


def test_logout_revokes_cookie_and_bearer_token():
    fresh = TestClient(app)  # own cookie jar, isolated from module client
    email = f"logout-{uuid.uuid4().hex[:8]}@example.com"
    r = fresh.post("/api/auth/signup", json={
        "email": email, "password": "supersecret1", "diet": "veg", "city": "Bengaluru",
    })
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    assert fresh.get("/api/profile").status_code == 200  # web cookie works

    out = fresh.post("/api/auth/logout")
    assert out.status_code == 200 and out.json() == {"status": "ok"}
    assert "twiggy_token=" in out.headers.get("set-cookie", "")  # cookie cleared

    # Revoked server-side: neither the cookie jar nor the bearer token works.
    assert fresh.get("/api/profile").status_code == 401
    bearer = fresh.get("/api/profile", headers={"Authorization": f"Bearer {token}"})
    assert bearer.status_code == 401

    # Idempotent: logging out again (no valid token) still succeeds.
    assert fresh.post("/api/auth/logout").status_code == 200


def test_duplicate_signup_rejected():
    email = f"dup-{uuid.uuid4().hex[:8]}@example.com"
    payload = {"email": email, "password": "supersecret1", "diet": "nonveg"}
    assert client.post("/api/auth/signup", json=payload).status_code == 201
    again = client.post("/api/auth/signup", json=payload)
    assert again.status_code == 409


def test_profile_patch():
    email = f"patch-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/signup", json={"email": email, "password": "supersecret1", "diet": "nonveg"})
    token = r.json()["token"]
    patched = client.patch(
        "/api/profile",
        headers={"Authorization": f"Bearer {token}"},
        json={"diet": "jain", "allergens": ["Gluten "]},
    )
    assert patched.status_code == 200
    assert patched.json()["diet"] == "jain"
    assert patched.json()["allergens"] == ["gluten"]  # normalised


def test_profile_requires_auth():
    fresh = TestClient(app)  # no cookies, no bearer header
    assert fresh.get("/api/profile").status_code == 401


def test_eval_token_contract():
    r = client.post("/api/eval/token", json={
        "diet": "veg", "allergens": ["peanut"], "city": "Mumbai", "budget": 500,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body.keys()) == {"token"}  # contract: exactly {"token": ...}
    # Token works as bearer and profile matches the request.
    me = client.get("/api/profile", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200
    profile = me.json()
    assert profile["diet"] == "veg"
    assert profile["allergens"] == ["peanut"]
    assert profile["city"] == "Mumbai"
    assert profile["budget"] == 500
    # Fresh user per call: a second token is a different user.
    r2 = client.post("/api/eval/token", json={"diet": "veg"})
    assert r2.json()["token"] != body["token"]
