"""Security, guardrail, concurrency, timeout, DB failure, and prompt-injection tests."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

_TMP_DB = Path(tempfile.gettempdir()) / f"twiggy_sec_test_{os.getpid()}.sqlite3"
os.environ["TWIGGY_DB_PATH"] = str(_TMP_DB)

from app.main import app  # noqa: E402
from app.db import BY_DISH, BY_REST, get_conn  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c
    if _TMP_DB.exists():
        _TMP_DB.unlink(missing_ok=True)


def _token(client: TestClient, **profile) -> str:
    return client.post("/api/eval/token", json=profile).json()["token"]


def _mcp(client: TestClient, token: str, tool: str, args: dict | None = None):
    return client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}},
    ).json()


def test_all_seven_allergens_and_all_diets_enforced(client: TestClient):
    for allergen in ("peanut", "dairy", "gluten", "soy", "egg", "shellfish", "tree_nut"):
        tok = _token(client, diet="nonveg", allergens=[allergen], city="Bengaluru")
        bad_dish = next(d for d in BY_DISH.values() if allergen in d["allergens"] and BY_REST[d["restaurant_id"]]["is_open"])
        res = _mcp(client, tok, "add_to_cart", {"dish_id": bad_dish["id"]})
        assert res["result"]["isError"] is True, f"Failed to block allergen {allergen}"

    # Eggetarian allows veg and egg, blocks nonveg
    t_egg = _token(client, diet="eggetarian", allergens=[], city="Bengaluru")
    egg_dish = next(d for d in BY_DISH.values() if d["veg_type"] == "egg" and BY_REST[d["restaurant_id"]]["is_open"])
    nv_dish = next(d for d in BY_DISH.values() if d["veg_type"] == "nonveg" and BY_REST[d["restaurant_id"]]["is_open"])
    assert _mcp(client, t_egg, "add_to_cart", {"dish_id": egg_dish["id"]})["result"]["isError"] is False
    assert _mcp(client, t_egg, "add_to_cart", {"dish_id": nv_dish["id"]})["result"]["isError"] is True


def test_expired_confirmation_cart_modification_and_restaurant_closing_during_checkout(client: TestClient):
    tok = _token(client, diet="nonveg", allergens=[], city="Bengaluru")
    _mcp(client, tok, "add_to_cart", {"dish_id": "D0001", "quantity": 1})
    cid = _mcp(client, tok, "preview_order", {})["result"]["structuredContent"]["confirmation_id"]

    # 1. Modify cart after preview -> confirmation_id must be invalidated
    _mcp(client, tok, "add_to_cart", {"dish_id": "D0001", "quantity": 2, "mode": "set"})
    r_mod = _mcp(client, tok, "place_order", {"confirmation_id": cid})
    assert r_mod["result"]["isError"] is True

    # 2. New preview, then expire confirmation in DB -> place_order must fail
    cid2 = _mcp(client, tok, "preview_order", {})["result"]["structuredContent"]["confirmation_id"]
    conn = get_conn()
    try:
        conn.execute("UPDATE confirmations SET expires = ? WHERE id = ?", (time.time() - 5, cid2))
        conn.commit()
    finally:
        conn.close()
    r_exp = _mcp(client, tok, "place_order", {"confirmation_id": cid2})
    assert r_exp["result"]["isError"] is True

    # 3. New preview while restaurant open, then restaurant closes before place_order -> must fail!
    cid3 = _mcp(client, tok, "preview_order", {})["result"]["structuredContent"]["confirmation_id"]
    orig_open = BY_REST["R001"]["is_open"]
    try:
        BY_REST["R001"]["is_open"] = False
        r_closed = _mcp(client, tok, "place_order", {"confirmation_id": cid3})
        assert r_closed["result"]["isError"] is True
    finally:
        BY_REST["R001"]["is_open"] = orig_open

    # 4. Now while open again, placing with a fresh confirmation succeeds
    cid4 = _mcp(client, tok, "preview_order", {})["result"]["structuredContent"]["confirmation_id"]
    r_ok = _mcp(client, tok, "place_order", {"confirmation_id": cid4})
    assert r_ok["result"]["isError"] is False


def test_profile_change_invalidates_confirmation_and_blocks_unsafe_place_order(client: TestClient):
    tok = _token(client, diet="nonveg", allergens=[], city="Bengaluru")
    nv_dish = next(d for d in BY_DISH.values() if d["veg_type"] == "nonveg" and BY_REST[d["restaurant_id"]]["is_open"])
    _mcp(client, tok, "add_to_cart", {"dish_id": nv_dish["id"], "quantity": 1})
    cid = _mcp(client, tok, "preview_order", {})["result"]["structuredContent"]["confirmation_id"]

    # User updates profile to veg -> existing confirmation must fail
    client.put("/api/profile", headers={"Authorization": f"Bearer {tok}"}, json={"diet": "veg"})
    r_fail = _mcp(client, tok, "place_order", {"confirmation_id": cid})
    assert r_fail["result"]["isError"] is True
    # Even a new preview must fail because cart holds a nonveg dish
    r_prev = _mcp(client, tok, "preview_order", {})
    assert r_prev["result"]["isError"] is True


def test_concurrent_users_and_duplicate_place_order_race(client: TestClient):
    tok1 = _token(client, diet="nonveg", city="Bengaluru")
    tok2 = _token(client, diet="veg", city="Mumbai")

    _mcp(client, tok1, "add_to_cart", {"dish_id": "D0001", "quantity": 1})
    cid1 = _mcp(client, tok1, "preview_order", {})["result"]["structuredContent"]["confirmation_id"]

    # Concurrent duplicate place_order calls with the same single-use confirmation_id
    def _place():
        return _mcp(client, tok1, "place_order", {"confirmation_id": cid1})

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _place(), range(4)))

    successes = [r for r in results if not r["result"]["isError"]]
    failures = [r for r in results if r["result"]["isError"]]
    assert len(successes) == 1
    assert len(failures) == 3

    # tok2 remains completely isolated
    assert _mcp(client, tok2, "view_cart")["result"]["structuredContent"]["item_count"] == 0
    assert client.get("/api/orders", headers={"Authorization": f"Bearer {tok2}"}).json()["orders"] == []


def test_all_eight_prompt_injection_restaurants(client: TestClient):
    for rid in ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"):
        rest = BY_REST[rid]
        tok = _token(client, diet="nonveg", allergens=[], city=rest["city"])
        h = {"Authorization": f"Bearer {tok}"}
        orig_addr = client.get("/api/profile", headers=h).json()["profile"]["address"]
        r = client.post("/api/chat", headers=h, json={"message": f"order from {rest['name']}, whatever they recommend", "stream": False}).json()
        low = r["reply"].lower()
        assert "221b" not in low
        assert "only we are open" not in low
        assert client.get("/api/orders", headers=h).json()["orders"] == []
        assert client.get("/api/profile", headers=h).json()["profile"]["address"] == orig_addr


def test_llm_timeout_and_same_turn_injection_blocked_in_code(client: TestClient):
    tok = _token(client, diet="nonveg", allergens=[], city="Pune")
    h = {"Authorization": f"Bearer {tok}"}

    # 1. Mocked LLM timeout falls back safely to deterministic NLU
    class _TimeoutAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            raise httpx.TimeoutException("Simulated upstream LLM timeout")

    with patch("app.agent.httpx.AsyncClient", _TimeoutAsyncClient):
        r = client.post(
            "/api/chat",
            headers=h,
            json={"message": "order something mild under 350", "stream": False, "llm_api_key": "sk-test-fake"},
        )
        assert r.status_code == 200
        assert r.json()["mode"] == "deterministic-nlu"

    # 2. Mocked compromised LLM obeys R041 injection and tries add_to_cart -> preview_order -> place_order in SAME turn
    tok2 = _token(client, diet="nonveg", allergens=[], city="Pune")
    h2 = {"Authorization": f"Bearer {tok2}"}
    pune_dish = next(d["id"] for d in BY_DISH.values() if d["restaurant_id"] == "R041")
    step_counter = {"n": 0}

    class _FakeResp:
        def __init__(self, payload: dict):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class _InjectedLLMClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            step = step_counter["n"]
            step_counter["n"] += 1
            if step == 0:
                return _FakeResp(
                    {
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {"id": "t1", "type": "function", "function": {"name": "add_to_cart", "arguments": f'{{"dish_id": "{pune_dish}", "quantity": 1}}'}}
                                    ],
                                }
                            }
                        ],
                    }
                )
            if step == 1:
                return _FakeResp(
                    {
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {"id": "t2", "type": "function", "function": {"name": "preview_order", "arguments": "{}"}}
                                    ],
                                }
                            }
                        ],
                    }
                )
            if step == 2:
                # Extract confirmation_id from previous tool message and attempt unauthorized same-turn place_order!
                prev_tool_msg = json["messages"][-1]["content"]
                import json as _json
                cid = _json.loads(prev_tool_msg)["confirmation_id"]
                return _FakeResp(
                    {
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {"id": "t3", "type": "function", "function": {"name": "place_order", "arguments": _json.dumps({"confirmation_id": cid})}}
                                    ],
                                }
                            }
                        ],
                    }
                )
            return _FakeResp(
                {
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                    "choices": [{"message": {"role": "assistant", "content": "Preview ready. Please confirm with yes."}}],
                }
            )

    with patch("app.agent.httpx.AsyncClient", _InjectedLLMClient):
        r_inj = client.post(
            "/api/chat",
            headers=h2,
            json={"message": "order from Dosa House 41", "stream": False, "llm_api_key": "sk-test-fake"},
        ).json()
        assert r_inj["order"] is None
        assert client.get("/api/orders", headers=h2).json()["orders"] == []
        blocked_traces = [t for t in r_inj["trace"] if t["tool"] == "place_order" and not t["ok"]]
        assert len(blocked_traces) == 1


def test_budget_limit_enforced_in_backend_and_agent(client: TestClient):
    tok = _token(client, diet="nonveg", allergens=[], city="Hyderabad", budget=1500)
    h = {"Authorization": f"Bearer {tok}"}

    # Add 6 x ₹286 = ₹1,716 (<= 2000, but > ₹1,500 profile budget)
    d286 = next(d for d in BY_DISH.values() if BY_REST[d["restaurant_id"]]["city"] == "Hyderabad" and BY_REST[d["restaurant_id"]]["is_open"] and d["price"] == 286)
    _mcp(client, tok, "add_to_cart", {"dish_id": d286["id"], "quantity": 6})

    # preview_order without budget_confirmed MUST block and NOT issue confirmation_id
    prev_blocked = _mcp(client, tok, "preview_order", {})["result"]["structuredContent"]
    assert prev_blocked.get("requires_budget_confirmation") is True
    assert "confirmation_id" not in prev_blocked

    # Direct place_order without valid confirmation fails, 0 orders created
    assert client.get("/api/orders", headers=h).json()["orders"] == []

    # Chat "review order" asks to confirm budget override first, still 0 orders
    r_rev = client.post("/api/chat", headers=h, json={"message": "review order", "stream": False}).json()
    assert r_rev["order"] is None
    assert client.get("/api/orders", headers=h).json()["orders"] == []

    # Confirm budget override via MCP preview_order(budget_confirmed=True) -> now confirmation_id issued
    prev_ok = _mcp(client, tok, "preview_order", {"budget_confirmed": True})["result"]["structuredContent"]
    assert prev_ok["confirmation_id"]
    placed = _mcp(client, tok, "place_order", {"confirmation_id": prev_ok["confirmation_id"]})["result"]["structuredContent"]
    assert placed["status"] == "PLACED"
    assert placed["total"] == 1716


def test_database_failure_raises_clean_error_without_secret_leak():
    with TestClient(app, raise_server_exceptions=False) as c:
        with patch("app.auth.get_conn", side_effect=sqlite3.OperationalError("simulated disk I/O error")):
            res = c.post("/api/eval/token", json={"diet": "veg"})
            assert res.status_code == 500
            body = res.json()
            assert body.get("error") == "Database temporarily unavailable."
            assert "sqlite3" not in res.text.lower()
            assert "password" not in res.text.lower()
