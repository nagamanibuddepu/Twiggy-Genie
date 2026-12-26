"""Frontend asset, SSE streaming, JS syntax, and full end-to-end multi-turn journey tests."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

_TMP_DB = Path(tempfile.gettempdir()) / f"twiggy_e2e_test_{os.getpid()}.sqlite3"
os.environ["TWIGGY_DB_PATH"] = str(_TMP_DB)

from app.main import app  # noqa: E402
from app.config import ROOT_DIR  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c
    if _TMP_DB.exists():
        _TMP_DB.unlink(missing_ok=True)


def test_frontend_html_assets_and_js_syntax(client: TestClient):
    html_res = client.get("/")
    assert html_res.status_code == 200
    html = html_res.text
    for required_id in (
        'id="chatForm"',
        'id="exploreGrid"',
        'id="cartItems"',
        'id="previewModal"',
        'id="profileModal"',
        'id="view-mcp"',
        'id="view-orders"',
        'id="view-group"',
        'value="veg"',
        'value="jain"',
        'value="eggetarian"',
        'value="nonveg"',
    ):
        assert required_id in html

    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/api/mcp/schema").status_code == 200
    assert client.get("/api/context?city=Mumbai").status_code == 200

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run([node_bin, "--check", str(ROOT_DIR / "web" / "app.js")], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_sse_chat_streaming_and_orders_stream(client: TestClient):
    tok = client.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"}).json()["token"]
    with client.stream(
        "POST",
        "/api/chat",
        headers={"Authorization": f"Bearer {tok}"},
        json={"message": "order something spicy under 300 in 30 minutes", "stream": True},
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert "event: trace" in body
    assert "event: token" in body
    assert "event: cards" in body
    assert "event: cart" in body
    assert "event: done" in body

    # /api/orders/stream requires valid token
    assert client.get("/api/orders/stream").status_code == 401


def test_end_to_end_multiturn_journey_and_group_order(client: TestClient):
    # 1. Signup
    signup = client.post(
        "/api/signup",
        json={
            "email": "e2e_user@twiggy.ai",
            "password": "strongpassword123",
            "profile": {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"], "budget": 1000},
        },
    )
    assert signup.status_code == 201
    tok = signup.json()["token"]
    h = {"Authorization": f"Bearer {tok}"}

    # 2. Ambiguous "make it two" -> asks clarifying question
    r1 = client.post("/api/chat", headers=h, json={"message": "make it two", "stream": False}).json()
    assert r1["clarification_asked"] is True

    # 3. Answer with dish name -> remembers quantity 2 and creates preview!
    r2 = client.post("/api/chat", headers=h, json={"message": "masala dosa", "stream": False}).json()
    assert r2["cart"]["item_count"] == 2
    assert r2["preview"] is not None
    assert r2["order"] is None

    # 4. Swap for milder dish
    r3 = client.post("/api/chat", headers=h, json={"message": "swap for something less spicy", "stream": False}).json()
    assert len(r3["cart"]["items"]) == 1
    assert r3["cart"]["items"][0]["quantity"] == 2

    # 5. Preview and confirm
    r4 = client.post("/api/chat", headers=h, json={"message": "review order", "stream": False}).json()
    assert r4["preview"] is not None and r4["preview"]["confirmation_id"], f"Unexpected r4={r4}"
    r5 = client.post("/api/chat", headers=h, json={"message": "yes", "stream": False}).json()
    assert r5["order"] is not None, f"Expected placed order, got r5={r5}, r4={r4}"
    oid = r5["order"]["order_id"]
    assert r5["order"]["status"] == "PLACED"

    # 6. Track & cancel via chat
    r6 = client.post("/api/chat", headers=h, json={"message": "track my order", "stream": False}).json()
    assert r6["order"]["order_id"] == oid
    r7 = client.post("/api/chat", headers=h, json={"message": "cancel my order", "stream": False}).json()
    assert r7["order"]["status"] == "CANCELLED"

    # 7. Group order flow (public view omits host_user_id)
    grp = client.post("/api/groups", headers=h, json={"title": "Team Lunch"}).json()
    gid = grp["group_id"]
    pub_grp = client.get(f"/api/groups/{gid}").json()
    assert "host_user_id" not in pub_grp
    add_g = client.post(
        f"/api/groups/{gid}/items",
        json={"participant_name": "Kiran", "dish_id": "D0001", "quantity": 1, "diet": "veg", "allergens": []},
    )
    assert add_g.status_code == 200
    merge_g = client.post(f"/api/groups/{gid}/merge", headers=h)
    assert merge_g.status_code == 200
    assert merge_g.json()["cart"]["item_count"] == 1
