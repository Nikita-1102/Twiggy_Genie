"""Step 10 tests: SSE streams + static UI serving (real Postgres).

No live LLM needed: the chat extractor is faked, the deterministic workflow
and the SSE endpoints run for real.
Prerequisite: docker compose up -d --wait && uv run python scripts/seed_db.py
"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from twiggy_genie.llm import ExtractResult, Slots
from twiggy_genie.app import app


class FakeExtractor:
    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = 0

    def __call__(self, text, context=None):
        self.calls += 1
        return ExtractResult(slots=self.queue.pop(0), provider="fake")


def dosa_slots():
    return Slots(intent="order", dish_query="Mysore Masala Dosa", quantity=1,
                 max_total=500, dish_id="D0001")


def auth_client(monkeypatch, queue):
    import twiggy_genie.app as app_module

    monkeypatch.setattr(app_module, "llm_extract_slots", FakeExtractor(queue))
    client = TestClient(app)
    r = client.post("/api/eval/token", json={"diet": "veg", "allergens": [],
                                             "city": "Bengaluru", "budget": 500})
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['token']}"}
    return client, headers


def parse_events(text: str):
    events = []
    for block in text.split("\n\n"):
        if not block.strip().startswith("event:"):
            continue
        lines = block.splitlines()
        event = lines[0].removeprefix("event:").strip()
        data = json.loads(lines[1].removeprefix("data:").strip())
        events.append((event, data))
    return events


def test_chat_stream_emits_trace_tokens_cart_and_done(monkeypatch):
    client, headers = auth_client(monkeypatch, [dosa_slots()])
    r = client.post("/api/agent/chat/stream", headers=headers,
                    json={"text": "order a dosa", "state": {}})
    assert r.status_code == 200, r.text
    events = parse_events(r.text)
    kinds = [e for e, _ in events]
    assert kinds[0] == "tool_result" and "token" in kinds
    assert "cart_updated" in kinds and kinds[-1] == "done"
    reply = " ".join(d["text"] for e, d in events if e == "token")
    assert "Mysore Masala Dosa" in reply
    done = events[-1][1]
    assert done["state"]["awaiting"] == "confirm" and done["order"] is None

    # second turn over the stream places the order (deterministic 'yes')
    r2 = client.post("/api/agent/chat/stream", headers=headers,
                     json={"text": "yes", "state": done["state"]})
    events2 = parse_events(r2.text)
    assert "order_status" in [e for e, _ in events2]
    assert events2[-1][1]["order"]["status"] == "PLACED"


def test_order_stream_emits_first_status_immediately(monkeypatch):
    client, headers = auth_client(monkeypatch, [dosa_slots()])
    # place an order first (JSON endpoint, fake extractor already queued)
    t1 = client.post("/api/agent/chat", headers=headers,
                     json={"text": "order a dosa", "state": {}}).json()
    placed = client.post("/api/agent/chat", headers=headers,
                         json={"text": "yes", "state": t1["state"]}).json()
    oid = placed["order"]["id"]

    with client.stream("GET", f"/api/orders/{oid}/stream", headers=headers) as r:
        assert r.status_code == 200
        first = None
        for line in r.iter_lines():
            if line.startswith("data:"):
                first = json.loads(line.removeprefix("data:").strip())
                break
    assert first["id"] == oid and first["status"] == "PLACED"


def test_order_stream_unknown_order_emits_error_event(monkeypatch):
    client, headers = auth_client(monkeypatch, [])
    r = client.get("/api/orders/999999999/stream", headers=headers)
    events = parse_events(r.text)
    assert events == [("error", {"code": "ORDER_NOT_FOUND",
                                  "message": "Order not found."})]


def test_root_serves_ui_and_static_assets():
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200
    for marker in ("Twiggy Genie", 'id="chat-form"', 'id="cart-panel"', 'id="trace-list"'):
        assert marker in page.text
    # Login-first layout: topbar actions (profile dropdown + logout), app shell
    # hidden until login, profile form inside the dropdown.
    for marker in ('id="topbar-actions"', 'id="profile-toggle"', 'id="profile-menu"',
                   'id="logout-button"', 'id="app-shell"', 'id="profile-name"'):
        assert marker in page.text

    js = client.get("/static/app.js")
    assert js.status_code == 200
    for fn in ("renderCart", "renderTrace", "EventSource", "AbortController",
               "resetSessionView", "showAppView", "showAuthView", "onLogout",
               "currentCity", "City badal gayi"):
        assert fn in js.text
    assert "localStorage" not in js.text  # tokens stay in the httpOnly cookie only

    css = client.get("/static/style.css")
    assert css.status_code == 200 and "grid-template-columns" in css.text
