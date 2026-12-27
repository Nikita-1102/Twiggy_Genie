"""Step 8 tests: MCP server over real HTTP (live uvicorn + MCP client).

Prerequisite: docker compose up -d --wait && uv run python scripts/seed_db.py
"""

import asyncio
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from twiggy_genie.database import get_connection

ROOT = Path(__file__).resolve().parents[1]
PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"

EXPECTED_TOOLS = {
    "search_restaurants", "get_menu", "add_to_cart", "view_cart",
    "preview_order", "place_order", "track_order", "cancel_order",
}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    log = tmp_path_factory.mktemp("uvicorn") / "uvicorn.log"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "twiggy_genie.app:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, stdout=open(log, "wb"), stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(60):
            if proc.poll() is not None:
                raise RuntimeError(f"uvicorn died: {log.read_text()[-2000:]}")
            try:
                with urllib.request.urlopen(BASE + "/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError(f"server did not start: {log.read_text()[-2000:]}")
        yield BASE
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _extract(result):
    structured = getattr(result, "structuredContent", None)
    if structured:
        return structured
    text = result.content[0].text if getattr(result, "content", None) else ""
    try:
        return json.loads(text)
    except Exception:
        return text


async def _with_session(token, work):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = httpx2.AsyncClient(headers=headers, timeout=30)
    try:
        async with streamable_http_client(BASE + "/mcp", http_client=client) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                return await work(session)
    finally:
        await client.aclose()


def run_mcp(token, work):
    return asyncio.run(_with_session(token, work))


def eval_token(**overrides):
    payload = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}
    payload.update(overrides)
    with httpx2.Client(base_url=BASE) as http:
        r = http.post("/api/eval/token", json=payload)
        assert r.status_code == 200, r.text
        return r.json()["token"]


def test_mcp_tools_listed(server):
    token = eval_token()

    async def work(session):
        listed = await session.list_tools()
        return {t.name for t in listed.tools}

    assert run_mcp(token, work) == EXPECTED_TOOLS


def test_mcp_requires_auth(server):
    async def work(session):
        return await session.list_tools()

    with pytest.raises(Exception):
        run_mcp(None, work)


def test_mcp_full_order_flow(server):
    token = eval_token()

    async def work(session):
        search = _extract(await session.call_tool("search_restaurants", {}))
        menu = _extract(await session.call_tool("get_menu", {"restaurant_id": "R001"}))
        cart = _extract(await session.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1}))
        preview = _extract(await session.call_tool("preview_order", {}))
        placed = _extract(await session.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]}))
        tracked = _extract(await session.call_tool("track_order", {"order_id": placed["id"]}))
        replay = await session.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]})
        return search, menu, cart, preview, placed, tracked, replay

    search, menu, cart, preview, placed, tracked, replay = run_mcp(token, work)
    assert search["count"] > 0
    assert all(r["city"] == "Bengaluru" and r["is_open"] for r in search["restaurants"])
    assert any(d["id"] == "D0001" for d in menu["dishes"])
    assert any(f["dish_id"] == "D0002" for f in menu["filtered_out"])
    assert cart["total"] == 343
    assert placed["status"] == "PLACED"
    assert tracked["status"] == "PLACED"
    assert replay.is_error and "CONFIRMATION_USED" in replay.content[0].text


def test_mcp_allergen_blocked(server):
    token = eval_token()
    with get_connection() as conn:
        dish_id = conn.execute(
            "SELECT d.id FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
            "WHERE r.city = 'Bengaluru' AND r.is_open AND 'peanut' = ANY(d.allergens) AND d.veg_type = 'veg' LIMIT 1"
        ).fetchone()[0]

    async def work(session):
        return await session.call_tool("add_to_cart", {"dish_id": dish_id})

    result = run_mcp(token, work)
    assert result.is_error
    assert "ALLERGEN_CONFLICT" in result.content[0].text
