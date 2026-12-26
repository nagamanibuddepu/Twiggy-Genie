"""Commerce API, MCP Streamable HTTP protocol, ETA, opening hours, and order simulator tests."""
from __future__ import annotations

import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

_TMP_DB = Path(tempfile.gettempdir()) / f"twiggy_mcp_test_{os.getpid()}.sqlite3"
os.environ["TWIGGY_DB_PATH"] = str(_TMP_DB)

from app.main import app  # noqa: E402
from app.commerce import is_within_open_hours, parse_open_hours  # noqa: E402
from app.db import BY_DISH, BY_REST, get_conn  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c
    if _TMP_DB.exists():
        _TMP_DB.unlink(missing_ok=True)


def _token(client: TestClient, **profile) -> str:
    return client.post("/api/eval/token", json=profile).json()["token"]


def _mcp(client: TestClient, token: str, method: str, params: dict | None = None, headers: dict | None = None):
    h = {"Authorization": f"Bearer {token}", **(headers or {})}
    return client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def test_open_hours_and_eta_calculation(client: TestClient):
    assert parse_open_hours("10:00-23:00") == (600, 1380)
    assert parse_open_hours("18:00-02:00") == (1080, 120)
    ist = timezone(timedelta(hours=5, minutes=30))
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 23, 30, tzinfo=ist)) is True
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 1, 15, tzinfo=ist)) is True
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 12, 0, tzinfo=ist)) is False

    tok = _token(client, diet="nonveg", city="Bengaluru", lat=12.9716, lng=77.5946)
    menu = _mcp(client, tok, "tools/call", {"name": "get_menu", "arguments": {"restaurant_id": "R001"}}).json()["result"]["structuredContent"]
    assert menu["restaurant"]["id"] == "R001"
    assert len(menu["dishes"]) == 25
    d0 = menu["dishes"][0]
    assert d0["eta_minutes"] >= d0["prep_minutes"] + 8


def test_all_search_filters_and_closed_exclusion(client: TestClient):
    tok = _token(client, diet="veg", allergens=["peanut"], city="Bengaluru")
    res = _mcp(
        client,
        tok,
        "tools/call",
        {
            "name": "search_restaurants",
            "arguments": {
                "city": "Bengaluru",
                "cuisine": "South Indian",
                "veg": True,
                "max_price": 350,
                "min_spice": 1,
                "max_spice": 3,
                "min_rating": 3.5,
                "max_eta": 45,
            },
        },
    ).json()["result"]["structuredContent"]
    assert res["count"] > 0
    for grp in res["restaurants"]:
        assert grp["restaurant"]["is_open"] is True
        assert grp["restaurant"]["city"] == "Bengaluru"
        assert "south indian" in grp["restaurant"]["cuisine"].lower()
        assert grp["restaurant"]["rating"] >= 3.5
        for d in grp["dishes"]:
            assert d["veg_type"] == "veg"
            assert "peanut" not in d["allergens"]
            assert d["price"] <= 350
            assert 1 <= d["spice_level"] <= 3
            assert d["eta_minutes"] <= 45

    # Invalid filter types return structured tool error, never 500
    bad = _mcp(client, tok, "tools/call", {"name": "search_restaurants", "arguments": {"max_price": "abc"}}).json()
    assert bad["result"]["isError"] is True


def test_rest_commerce_endpoints_and_quantity_lifecycle(client: TestClient):
    tok = _token(client, diet="nonveg", city="Bengaluru", budget=500)
    h = {"Authorization": f"Bearer {tok}"}

    assert client.get("/api/restaurants/R001/menu", headers=h).status_code == 200
    assert client.get("/api/restaurants/R999/menu", headers=h).status_code == 404

    add_r = client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": 2, "mode": "add"})
    assert add_r.status_code == 200
    assert add_r.json()["cart"]["item_count"] == 2
    assert add_r.json()["cart"]["total"] == BY_DISH["D0001"]["price"] * 2

    set_r = client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": 1, "mode": "set"})
    assert set_r.status_code == 200
    assert set_r.json()["cart"]["item_count"] == 1

    prev_r = client.post("/api/orders/preview", headers=h, json={})
    assert prev_r.status_code == 200
    cid = prev_r.json()["confirmation_id"]

    ord_r = client.post("/api/orders", headers=h, json={"confirmation_id": cid})
    assert ord_r.status_code == 201
    oid = ord_r.json()["order_id"]

    assert client.get(f"/api/orders/{oid}", headers=h).status_code == 200
    assert client.post(f"/api/orders/{oid}/cancel", headers=h).json()["status"] == "CANCELLED"

    # Cart delete item check
    client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": 1, "mode": "add"})
    del_r = client.delete("/api/cart/items/D0001", headers=h)
    assert del_r.status_code == 200
    assert del_r.json()["cart"]["item_count"] == 0


def test_mcp_streamable_http_protocol_sessions_and_errors(client: TestClient):
    tok1 = _token(client, diet="veg", city="Bengaluru")
    tok2 = _token(client, diet="veg", city="Bengaluru")

    # Initialize & session lifecycle
    init = _mcp(client, tok1, "initialize", {"protocolVersion": "2025-03-26"})
    assert init.status_code == 200
    sid = init.headers["Mcp-Session-Id"]
    assert init.json()["result"]["serverInfo"]["name"] == "twiggy-genie-mcp"

    notif = _mcp(client, tok1, "notifications/initialized", headers={"Mcp-Session-Id": sid})
    assert notif.status_code == 202

    ping = _mcp(client, tok1, "ping", headers={"Mcp-Session-Id": sid})
    assert ping.status_code == 200

    # Cross-user Mcp-Session-Id is rejected with 403
    cross = _mcp(client, tok2, "tools/list", headers={"Mcp-Session-Id": sid})
    assert cross.status_code == 403

    # JSON-RPC batch support
    batch = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {tok1}", "Mcp-Session-Id": sid},
        json=[
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
    )
    assert batch.status_code == 200
    assert len(batch.json()) == 2

    # Parse error, invalid request, method not found, unknown tool, invalid args
    bad_json = client.post("/mcp", headers={"Authorization": f"Bearer {tok1}"}, content="{bad")
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["code"] == -32700

    bad_req = client.post("/mcp", headers={"Authorization": f"Bearer {tok1}"}, json=[])
    assert bad_req.status_code == 400

    bad_method = _mcp(client, tok1, "nonexistent/method").json()
    assert bad_method["error"]["code"] == -32601

    bad_tool = _mcp(client, tok1, "tools/call", {"name": "hack_db", "arguments": {}}).json()
    assert bad_tool["result"]["isError"] is True

    extra_arg = _mcp(client, tok1, "tools/call", {"name": "get_menu", "arguments": {"restaurant_id": "R001", "extra": 1}}).json()
    assert extra_arg["result"]["isError"] is True

    # DELETE /mcp requires auth and terminates session
    assert client.delete("/mcp").status_code == 401
    assert client.delete("/mcp", headers={"Authorization": f"Bearer {tok1}", "Mcp-Session-Id": sid}).status_code == 204


def test_order_lifecycle_simulator_and_cancel_boundary(client: TestClient):
    tok = _token(client, diet="nonveg", city="Bengaluru")
    _mcp(client, tok, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": "D0001", "quantity": 1}})
    cid = _mcp(client, tok, "tools/call", {"name": "preview_order", "arguments": {}})["json"]() if False else None
    cid = _mcp(client, tok, "tools/call", {"name": "preview_order", "arguments": {}}).json()["result"]["structuredContent"]["confirmation_id"]
    oid = _mcp(client, tok, "tools/call", {"name": "place_order", "arguments": {"confirmation_id": cid}}).json()["result"]["structuredContent"]["order_id"]

    # Backdate created time by 32 seconds -> OUT_FOR_DELIVERY
    conn = get_conn()
    try:
        conn.execute("UPDATE orders SET created = ? WHERE id = ?", (time.time() - 32, oid))
        conn.commit()
    finally:
        conn.close()

    tracked = _mcp(client, tok, "tools/call", {"name": "track_order", "arguments": {"order_id": oid}}).json()["result"]["structuredContent"]
    assert tracked["status"] == "OUT_FOR_DELIVERY"

    # Cancellation must be blocked once OUT_FOR_DELIVERY
    cancel_err = _mcp(client, tok, "tools/call", {"name": "cancel_order", "arguments": {"order_id": oid}}).json()
    assert cancel_err["result"]["isError"] is True

    # Backdate by 50 seconds -> DELIVERED
    conn = get_conn()
    try:
        conn.execute("UPDATE orders SET created = ? WHERE id = ?", (time.time() - 50, oid))
        conn.commit()
    finally:
        conn.close()
    tracked2 = _mcp(client, tok, "tools/call", {"name": "track_order", "arguments": {"order_id": oid}}).json()["result"]["structuredContent"]
    assert tracked2["status"] == "DELIVERED"
