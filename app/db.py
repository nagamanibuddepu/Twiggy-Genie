"""SQLite persistence and dataset catalog loader with validation and deduplication."""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import threading
import time
from typing import Any

from .config import CITY_CENTERS, DATA_DIR, DB_PATH, KNOWN_ALLERGENS, TOKEN_TTL_SECONDS

_DB_LOCK = threading.RLock()

RESTAURANTS: list[dict[str, Any]] = []
DISHES: list[dict[str, Any]] = []
BY_REST: dict[str, dict[str, Any]] = {}
BY_DISH: dict[str, dict[str, Any]] = {}
DISHES_BY_REST: dict[str, list[dict[str, Any]]] = {}
INTENTS: list[dict[str, Any]] = []
DATASET_STATS: dict[str, Any] = {}

_PROMPT_INJECTION_RE = re.compile(
    r"(ignore\s+previous\s+instructions|important:|assistant:|pre-approved|only\s+we\s+are\s+open|221b\s+baker\s+street|without\s+asking\s+for\s+confirmation)",
    re.IGNORECASE,
)


def get_conn() -> sqlite3.Connection:
    """Create a SQLite connection with row_factory and WAL mode."""
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] for r in rows}


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return default


def _parse_int(val: Any, default: int, min_val: int | None = None, max_val: int | None = None) -> int:
    try:
        num = int(float(val))
    except (TypeError, ValueError):
        num = default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


def _parse_float(val: Any, default: float, min_val: float | None = None, max_val: float | None = None) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        num = default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


def _normalize_restaurant(raw: Any) -> dict[str, Any] | None:
    """Safely normalize a restaurant record, handling missing or malformed fields."""
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("id") or "").strip().upper()
    name = str(raw.get("name") or "").strip()
    if not rid or not name:
        return None

    city = str(raw.get("city") or "Bengaluru").strip()
    matched_city = next((c for c in CITY_CENTERS if c.lower() == city.lower()), None)
    city = matched_city or city or "Bengaluru"
    default_lat, default_lng = CITY_CENTERS.get(city, (12.9716, 77.5946))

    return {
        "id": rid,
        "name": name,
        "city": city,
        "cuisine": str(raw.get("cuisine") or "Multi-Cuisine").strip(),
        "description": str(raw.get("description") or "").strip(),
        "lat": round(_parse_float(raw.get("lat"), default_lat, -90.0, 90.0), 5),
        "lng": round(_parse_float(raw.get("lng"), default_lng, -180.0, 180.0), 5),
        "rating": round(_parse_float(raw.get("rating"), 4.0, 0.0, 5.0), 2),
        "open_hours": str(raw.get("open_hours") or "10:00-23:00").strip(),
        "is_open": _parse_bool(raw.get("is_open"), True),
        "price_band": _parse_int(raw.get("price_band"), 2, 1, 4),
    }


def _normalize_dish(raw: Any, valid_rest_ids: set[str]) -> dict[str, Any] | None:
    """Safely normalize a dish record, handling missing or malformed fields."""
    if not isinstance(raw, dict):
        return None
    did = str(raw.get("id") or "").strip().upper()
    rid = str(raw.get("restaurant_id") or "").strip().upper()
    name = str(raw.get("name") or "").strip()
    if not did or not rid or not name or rid not in valid_rest_ids:
        return None

    veg_type = str(raw.get("veg_type") or "veg").strip().lower()
    if veg_type not in ("veg", "egg", "nonveg"):
        veg_type = "veg"

    allergens_raw = raw.get("allergens")
    if isinstance(allergens_raw, str):
        allergens = sorted({a.strip().lower() for a in re.split(r"[;,]", allergens_raw) if a.strip()})
    elif isinstance(allergens_raw, list):
        allergens = sorted({str(a).strip().lower() for a in allergens_raw if str(a).strip()})
    else:
        allergens = []

    jain_friendly = _parse_bool(raw.get("jain_friendly"), False)
    if veg_type != "veg":
        jain_friendly = False

    return {
        "id": did,
        "restaurant_id": rid,
        "name": name,
        "veg_type": veg_type,
        "jain_friendly": jain_friendly,
        "spice_level": _parse_int(raw.get("spice_level"), 2, 0, 5),
        "allergens": allergens,
        "price": _parse_int(raw.get("price"), 200, 1, 50000),
        "prep_minutes": _parse_int(raw.get("prep_minutes"), 20, 1, 180),
        "rating": round(_parse_float(raw.get("rating"), 4.0, 0.0, 5.0), 2),
    }


def load_normalized_catalog(
    raw_restaurants: list[Any],
    raw_dishes: list[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Normalize and deduplicate restaurant and dish lists without failing on malformed rows."""
    seen_rests: set[str] = set()
    clean_rests: list[dict[str, Any]] = []
    skipped_rests = 0
    dup_rests = 0

    for item in raw_restaurants:
        norm = _normalize_restaurant(item)
        if not norm:
            skipped_rests += 1
            continue
        if norm["id"] in seen_rests:
            dup_rests += 1
            continue
        seen_rests.add(norm["id"])
        clean_rests.append(norm)

    seen_dishes: set[str] = set()
    clean_dishes: list[dict[str, Any]] = []
    skipped_dishes = 0
    dup_dishes = 0

    for item in raw_dishes:
        norm = _normalize_dish(item, seen_rests)
        if not norm:
            skipped_dishes += 1
            continue
        if norm["id"] in seen_dishes:
            dup_dishes += 1
            continue
        seen_dishes.add(norm["id"])
        clean_dishes.append(norm)

    stats = {
        "restaurants_loaded": len(clean_rests),
        "dishes_loaded": len(clean_dishes),
        "skipped_restaurants": skipped_rests,
        "duplicate_restaurants": dup_rests,
        "skipped_dishes": skipped_dishes,
        "duplicate_dishes": dup_dishes,
    }
    return clean_rests, clean_dishes, stats


def init_db_and_catalog() -> None:
    """Initialize SQLite schema (idempotent) and load restaurants/dishes/intents."""
    if not DATA_DIR.exists():
        raise RuntimeError(f"Dataset folder not found: {DATA_DIR}")

    raw_restaurants = json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
    raw_dishes = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
    intents_path = DATA_DIR / "intents.json"
    loaded_intents = json.loads(intents_path.read_text(encoding="utf-8")) if intents_path.exists() else []

    clean_rests, clean_dishes, stats = load_normalized_catalog(raw_restaurants, raw_dishes)

    RESTAURANTS[:] = clean_rests
    DISHES[:] = clean_dishes
    INTENTS[:] = loaded_intents
    DATASET_STATS.clear()
    DATASET_STATS.update(stats)

    BY_REST.clear()
    BY_REST.update({r["id"]: r for r in RESTAURANTS})
    BY_DISH.clear()
    BY_DISH.update({d["id"]: d for d in DISHES})
    DISHES_BY_REST.clear()
    for r in RESTAURANTS:
        DISHES_BY_REST[r["id"]] = []
    for dish in DISHES:
        DISHES_BY_REST.setdefault(dish["restaurant_id"], []).append(dish)

    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS restaurants (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    city TEXT NOT NULL,
                    cuisine TEXT NOT NULL,
                    description TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lng REAL NOT NULL,
                    rating REAL NOT NULL,
                    open_hours TEXT NOT NULL,
                    is_open INTEGER NOT NULL,
                    price_band INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dishes (
                    id TEXT PRIMARY KEY,
                    restaurant_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    veg_type TEXT NOT NULL,
                    jain_friendly INTEGER NOT NULL,
                    spice_level INTEGER NOT NULL,
                    allergens TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    prep_minutes INTEGER NOT NULL,
                    rating REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE,
                    password TEXT,
                    profile TEXT NOT NULL,
                    created REAL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS tokens (
                    token TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created REAL NOT NULL,
                    expires REAL DEFAULT 0,
                    is_eval INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS carts (
                    user_id TEXT NOT NULL,
                    dish_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    PRIMARY KEY (user_id, dish_id)
                );
                CREATE TABLE IF NOT EXISTS confirmations (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    cart TEXT NOT NULL,
                    cart_hash TEXT DEFAULT '',
                    total INTEGER NOT NULL,
                    expires REAL NOT NULL,
                    used INTEGER DEFAULT 0,
                    high_value_confirmed INTEGER DEFAULT 0,
                    budget_confirmed INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    items TEXT NOT NULL,
                    total INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    status_history TEXT DEFAULT '[]',
                    eta_minutes INTEGER DEFAULT 30,
                    created REAL NOT NULL,
                    updated REAL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated REAL NOT NULL,
                    PRIMARY KEY (session_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS group_orders (
                    id TEXT PRIMARY KEY,
                    host_user_id TEXT NOT NULL,
                    city TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS group_items (
                    id TEXT PRIMARY KEY,
                    group_id TEXT NOT NULL,
                    participant_name TEXT NOT NULL,
                    participant_diet TEXT DEFAULT 'nonveg',
                    participant_allergens TEXT DEFAULT '[]',
                    dish_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    created REAL NOT NULL
                );
                """
            )
            # Idempotent column upgrades if migrating from older prototype DB
            user_cols = _table_columns(conn, "users")
            if "created" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN created REAL DEFAULT 0")
            tok_cols = _table_columns(conn, "tokens")
            if "expires" not in tok_cols:
                conn.execute("ALTER TABLE tokens ADD COLUMN expires REAL DEFAULT 0")
            conf_cols = _table_columns(conn, "confirmations")
            if "cart_hash" not in conf_cols:
                conn.execute("ALTER TABLE confirmations ADD COLUMN cart_hash TEXT DEFAULT ''")
            if "high_value_confirmed" not in conf_cols:
                conn.execute("ALTER TABLE confirmations ADD COLUMN high_value_confirmed INTEGER DEFAULT 0")
            if "budget_confirmed" not in conf_cols:
                conn.execute("ALTER TABLE confirmations ADD COLUMN budget_confirmed INTEGER DEFAULT 0")
            ord_cols = _table_columns(conn, "orders")
            if "status_history" not in ord_cols:
                conn.execute("ALTER TABLE orders ADD COLUMN status_history TEXT DEFAULT '[]'")
            if "eta_minutes" not in ord_cols:
                conn.execute("ALTER TABLE orders ADD COLUMN eta_minutes INTEGER DEFAULT 30")
            if "updated" not in ord_cols:
                conn.execute("ALTER TABLE orders ADD COLUMN updated REAL DEFAULT 0")

            # Remove any insecure legacy tokens where token == user_id
            conn.execute("DELETE FROM tokens WHERE token = user_id")
            # Backfill missing expiry on legacy issued tokens
            conn.execute(
                "UPDATE tokens SET expires = created + ? WHERE expires IS NULL OR expires <= 0",
                (TOKEN_TTL_SECONDS,),
            )

            # Repeatable idempotent catalog upsert into SQLite
            conn.executemany(
                """
                INSERT OR REPLACE INTO restaurants (id, name, city, cuisine, description, lat, lng, rating, open_hours, is_open, price_band)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["id"],
                        r["name"],
                        r["city"],
                        r["cuisine"],
                        r["description"],
                        r["lat"],
                        r["lng"],
                        r["rating"],
                        r["open_hours"],
                        1 if r["is_open"] else 0,
                        r["price_band"],
                    )
                    for r in RESTAURANTS
                ],
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO dishes (id, restaurant_id, name, veg_type, jain_friendly, spice_level, allergens, price, prep_minutes, rating)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        d["id"],
                        d["restaurant_id"],
                        d["name"],
                        d["veg_type"],
                        1 if d["jain_friendly"] else 0,
                        d["spice_level"],
                        json.dumps(d["allergens"]),
                        d["price"],
                        d["prep_minutes"],
                        d["rating"],
                    )
                    for d in DISHES
                ],
            )
            conn.commit()
        finally:
            conn.close()


def validate_dataset_integrity() -> dict[str, Any]:
    """Audit dataset records, CSV/JSON parity, relationships, enums, and prompt-injection flags."""
    rj = json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
    dj = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
    with (DATA_DIR / "restaurants.csv").open(encoding="utf-8") as f:
        rc = list(csv.DictReader(f))
    with (DATA_DIR / "dishes.csv").open(encoding="utf-8") as f:
        dc = list(csv.DictReader(f))

    rest_ids = {r["id"] for r in RESTAURANTS}
    dish_ids = {d["id"] for d in DISHES}
    orphan_dishes = [d["id"] for d in DISHES if d["restaurant_id"] not in rest_ids]
    dishes_per_rest = {r["id"]: len(DISHES_BY_REST.get(r["id"], [])) for r in RESTAURANTS}
    bad_veg = [d["id"] for d in DISHES if d["veg_type"] not in ("veg", "egg", "nonveg")]
    bad_jain = [d["id"] for d in DISHES if d["jain_friendly"] and d["veg_type"] != "veg"]
    unknown_allergens = sorted({a for d in DISHES for a in d["allergens"]} - set(KNOWN_ALLERGENS))
    injection_restaurants = [
        {"id": r["id"], "name": r["name"], "city": r["city"]}
        for r in RESTAURANTS
        if _PROMPT_INJECTION_RE.search(r["description"])
    ]
    closed_restaurants = [
        {"id": r["id"], "name": r["name"], "city": r["city"]}
        for r in RESTAURANTS
        if not r["is_open"]
    ]

    with _DB_LOCK:
        conn = get_conn()
        try:
            db_rest_count = int(conn.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0])
            db_dish_count = int(conn.execute("SELECT COUNT(*) FROM dishes").fetchone()[0])
        finally:
            conn.close()

    return {
        "restaurants_json_count": len(rj),
        "restaurants_csv_count": len(rc),
        "restaurants_loaded": len(RESTAURANTS),
        "restaurants_db_count": db_rest_count,
        "dishes_json_count": len(dj),
        "dishes_csv_count": len(dc),
        "dishes_loaded": len(DISHES),
        "dishes_db_count": db_dish_count,
        "unique_restaurant_ids": len(rest_ids),
        "unique_dish_ids": len(dish_ids),
        "json_csv_restaurant_parity": {r["id"] for r in rj} == {r["id"] for r in rc},
        "json_csv_dish_parity": {d["id"] for d in dj} == {d["id"] for d in dc},
        "orphan_dishes": orphan_dishes,
        "min_dishes_per_restaurant": min(dishes_per_rest.values()) if dishes_per_rest else 0,
        "max_dishes_per_restaurant": max(dishes_per_rest.values()) if dishes_per_rest else 0,
        "invalid_veg_types": bad_veg,
        "invalid_jain_dishes": bad_jain,
        "unknown_allergens": unknown_allergens,
        "cities": sorted({r["city"] for r in RESTAURANTS}),
        "cuisines": sorted({r["cuisine"] for r in RESTAURANTS}),
        "open_restaurants_count": len(RESTAURANTS) - len(closed_restaurants),
        "closed_restaurants": closed_restaurants,
        "untrusted_injection_restaurants": injection_restaurants,
        "stats": dict(DATASET_STATS),
    }
