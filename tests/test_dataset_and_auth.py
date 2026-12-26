"""Dataset integrity, repeatable import, authentication, token expiry, and profile isolation tests."""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

_TMP_DB = Path(tempfile.gettempdir()) / f"twiggy_auth_test_{os.getpid()}.sqlite3"
os.environ["TWIGGY_DB_PATH"] = str(_TMP_DB)

from app.main import app  # noqa: E402
from app.db import (  # noqa: E402
    DISHES,
    RESTAURANTS,
    get_conn,
    init_db_and_catalog,
    load_normalized_catalog,
    validate_dataset_integrity,
)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c
    if _TMP_DB.exists():
        _TMP_DB.unlink(missing_ok=True)


def test_dataset_integrity_and_repeatability(client: TestClient):
    report = validate_dataset_integrity()
    assert report["restaurants_json_count"] == 120
    assert report["restaurants_csv_count"] == 120
    assert report["restaurants_loaded"] == 120
    assert report["restaurants_db_count"] == 120
    assert report["dishes_json_count"] == 3000
    assert report["dishes_csv_count"] == 3000
    assert report["dishes_loaded"] == 3000
    assert report["dishes_db_count"] == 3000
    assert report["unique_restaurant_ids"] == 120
    assert report["unique_dish_ids"] == 3000
    assert report["json_csv_restaurant_parity"] is True
    assert report["json_csv_dish_parity"] is True
    assert report["orphan_dishes"] == []
    assert report["min_dishes_per_restaurant"] == 25
    assert report["max_dishes_per_restaurant"] == 25
    assert report["invalid_veg_types"] == []
    assert report["invalid_jain_dishes"] == []
    assert report["unknown_allergens"] == []
    assert len(report["untrusted_injection_restaurants"]) == 8

    # Repeatable import does not duplicate records in memory or SQLite
    init_db_and_catalog()
    init_db_and_catalog()
    assert len(RESTAURANTS) == 120
    assert len(DISHES) == 3000
    report_after = validate_dataset_integrity()
    assert report_after["restaurants_db_count"] == 120
    assert report_after["dishes_db_count"] == 3000


def test_malformed_and_duplicate_dataset_records_handled_safely():
    raw_rests = [
        {"id": "R001", "name": "Test Rest", "city": "Bengaluru", "is_open": "false", "rating": "invalid"},
        {"id": "R001", "name": "Duplicate Rest", "city": "Mumbai"},
        {"name": "Missing ID"},
        "not_a_dict",
    ]
    raw_dishes = [
        {
            "id": "D0001",
            "restaurant_id": "R001",
            "name": "Upma",
            "veg_type": "unknown",
            "jain_friendly": "true",
            "spice_level": "99",
            "allergens": "peanut; dairy",
            "price": "bad",
            "prep_minutes": None,
        },
        {"id": "D0001", "restaurant_id": "R001", "name": "Dup Dish"},
        {"id": "D0002", "restaurant_id": "R999", "name": "Orphan Dish"},
    ]
    rests, dishes, stats = load_normalized_catalog(raw_rests, raw_dishes)
    assert len(rests) == 1
    assert rests[0]["is_open"] is False
    assert rests[0]["rating"] == 4.0
    assert len(dishes) == 1
    assert dishes[0]["veg_type"] == "veg"
    assert dishes[0]["jain_friendly"] is True
    assert dishes[0]["spice_level"] == 5
    assert dishes[0]["allergens"] == ["dairy", "peanut"]
    assert dishes[0]["price"] == 200
    assert stats["duplicate_restaurants"] == 1
    assert stats["duplicate_dishes"] == 1
    assert stats["skipped_restaurants"] == 2
    assert stats["skipped_dishes"] == 1


def test_eval_token_supports_all_diets_and_fresh_users(client: TestClient):
    tokens = []
    for diet in ("veg", "nonveg", "jain", "eggetarian"):
        r = client.post(
            "/api/eval/token",
            json={"diet": diet, "allergens": ["peanut"], "city": "Mumbai", "budget": 600},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["token"].startswith("tw_")
        assert body["profile"]["diet"] == diet
        assert body["profile"]["city"] == "Mumbai"
        assert body["profile"]["allergens"] == ["peanut"]
        assert body["profile"]["budget"] == 600
        tokens.append(body["token"])

    assert len(set(tokens)) == 4

    # Invalid diet rejected with 400
    bad = client.post("/api/eval/token", json={"diet": "keto"})
    assert bad.status_code == 400


def test_signup_validation_profile_updates_logout_and_token_expiry(client: TestClient):
    # Invalid signup validation
    assert client.post("/api/signup", json={"email": "not-an-email", "password": "password123"}).status_code == 400
    assert client.post("/api/signup", json={"email": "valid@test.in", "password": "short"}).status_code == 400

    # Valid signup
    r = client.post(
        "/api/signup",
        json={
            "email": "priya@test.in",
            "password": "password123",
            "profile": {"city": "Bengaluru", "diet": "jain", "allergens": ["dairy"], "budget": 700},
        },
    )
    assert r.status_code == 201
    tok = r.json()["token"]
    uid = r.json()["user_id"]

    # User ID itself must NEVER be accepted as a bearer token
    assert client.get("/api/profile", headers={"Authorization": f"Bearer {uid}"}).status_code == 401
    assert client.get("/api/profile", headers={"Authorization": "Bearer invalid_tok"}).status_code == 401
    assert client.get("/api/profile", headers={"Authorization": "Basic abc"}).status_code == 401

    # Profile update & city change resets coordinates when lat/lng not provided
    upd = client.put(
        "/api/profile",
        headers={"Authorization": f"Bearer {tok}"},
        json={"city": "Delhi", "lat": None, "lng": None, "budget": 900, "allergens": ["gluten", "soy"]},
    )
    assert upd.status_code == 200
    prof = upd.json()["profile"]
    assert prof["city"] == "Delhi"
    assert prof["lat"] == 28.6139
    assert prof["budget"] == 900
    assert prof["allergens"] == ["gluten", "soy"]

    # Verify profile persists across login
    login_r = client.post("/api/login", json={"email": "priya@test.in", "password": "password123"})
    assert login_r.status_code == 200
    tok2 = login_r.json()["token"]
    assert login_r.json()["profile"]["city"] == "Delhi"

    # Logout revokes tok2
    assert client.post("/api/logout", headers={"Authorization": f"Bearer {tok2}"}).status_code == 200
    assert client.get("/api/profile", headers={"Authorization": f"Bearer {tok2}"}).status_code == 401

    # Expired token rejected with 401 on both REST and /mcp
    conn = get_conn()
    try:
        conn.execute("UPDATE tokens SET expires = ? WHERE token = ?", (time.time() - 10, tok))
        conn.commit()
    finally:
        conn.close()

    assert client.get("/api/profile", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
    assert client.post("/mcp", headers={"Authorization": f"Bearer {tok}"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
