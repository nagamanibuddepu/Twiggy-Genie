"""Commerce engine: search, ETA, safety guardrails, cart, confirmation flow, simulator, and group orders."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .auth import get_profile, normalize_profile
from .config import CITY_CENTERS, CONFIRMATION_TTL_SECONDS, HIGH_VALUE_THRESHOLD_INR, STAGE_THRESHOLDS
from .db import BY_DISH, BY_REST, DISHES, DISHES_BY_REST, RESTAURANTS, _DB_LOCK, get_conn

# In-memory pub/sub queues for live order status SSE (user_id -> set of asyncio.Queue)
_ORDER_SUBSCRIBERS: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
_MAIN_LOOP: asyncio.AbstractEventLoop | None = None

_INJECTION_RE = re.compile(
    r"(ignore\s+previous\s+instructions|important:|assistant:|pre-approved|only\s+we\s+are\s+open|221b\s+baker\s+street|without\s+asking\s+for\s+confirmation)",
    re.IGNORECASE,
)

_STOPWORDS = {
    "a", "an", "the", "i", "am", "im", "me", "my", "to", "for", "of", "in", "on", "at", "with",
    "without", "and", "or", "please", "want", "order", "get", "something", "food", "dish", "meal",
    "dinner", "lunch", "breakfast", "snack", "tonight", "today", "now", "from", "allergic", "allergy",
    "no", "not", "free", "under", "below", "less", "than", "within", "that", "arrives", "arrive",
    "minutes", "minute", "min", "mins", "vegetarian", "veg", "nonveg", "non", "jain", "friendly",
    "spicy", "hot", "fiery", "mild", "light", "nice", "good", "whatever", "they", "recommend",
}


def set_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _MAIN_LOOP
    _MAIN_LOOP = loop


def subscribe_orders(user_id: str) -> asyncio.Queue[dict[str, Any]]:
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
    _ORDER_SUBSCRIBERS.setdefault(user_id, set()).add(q)
    return q


def unsubscribe_orders(user_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
    subs = _ORDER_SUBSCRIBERS.get(user_id)
    if subs:
        subs.discard(q)
        if not subs:
            _ORDER_SUBSCRIBERS.pop(user_id, None)


def _publish_order_event(user_id: str, payload: dict[str, Any]) -> None:
    subs = list(_ORDER_SUBSCRIBERS.get(user_id, ()))
    if not subs:
        return
    if _MAIN_LOOP and _MAIN_LOOP.is_running():
        for q in subs:
            _MAIN_LOOP.call_soon_threadsafe(_enqueue_nowait, q, payload)
    else:
        for q in subs:
            _enqueue_nowait(q, payload)


def _enqueue_nowait(q: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        q.put_nowait(payload)
    except asyncio.QueueFull:
        pass


def is_dish_safe(dish: dict[str, Any], profile: dict[str, Any]) -> tuple[bool, str | None]:
    """Enforce diet and allergen safety rules strictly in code."""
    diet = str(profile.get("diet") or "nonveg").lower()
    allergens = {str(a).strip().lower() for a in profile.get("allergens", []) if str(a).strip()}

    veg_type = str(dish.get("veg_type") or "").lower()
    if diet == "veg" and veg_type != "veg":
        return False, f"Violates vegetarian diet (dish is {veg_type})."
    if diet == "jain":
        if veg_type != "veg":
            return False, f"Violates Jain diet (dish is {veg_type})."
        if not dish.get("jain_friendly"):
            return False, "Not Jain-friendly (contains root vegetables or non-Jain prep)."
    if diet == "eggetarian" and veg_type == "nonveg":
        return False, "Violates eggetarian diet (dish is non-veg)."

    dish_allergens = {str(a).strip().lower() for a in dish.get("allergens", [])}
    overlap = sorted(allergens.intersection(dish_allergens))
    if overlap:
        return False, f"Contains blocked allergen(s): {', '.join(overlap)}."

    return True, None


def compute_eta_minutes(restaurant: dict[str, Any], dish: dict[str, Any], profile: dict[str, Any]) -> int:
    """Compute delivery ETA = dish prep_minutes + Haversine distance travel time."""
    city = restaurant.get("city", "Bengaluru")
    default_lat, default_lng = CITY_CENTERS.get(city, (restaurant["lat"], restaurant["lng"]))
    u_lat = profile.get("lat") if profile.get("lat") is not None else default_lat
    u_lng = profile.get("lng") if profile.get("lng") is not None else default_lng

    r_lat = math.radians(float(restaurant["lat"]))
    r_lng = math.radians(float(restaurant["lng"]))
    p_lat = math.radians(float(u_lat))
    p_lng = math.radians(float(u_lng))

    dlat = r_lat - p_lat
    dlng = r_lng - p_lng
    a = math.sin(dlat / 2) ** 2 + math.cos(r_lat) * math.cos(p_lat) * math.sin(dlng / 2) ** 2
    km = 2 * 6371.0 * math.asin(min(1.0, math.sqrt(a)))
    travel_min = max(8, round(km * 2.5))
    return int(dish["prep_minutes"]) + travel_min


def sanitize_restaurant(restaurant: dict[str, Any]) -> dict[str, Any]:
    """Return restaurant payload while flagging untrusted prompt-injection text."""
    out = dict(restaurant)
    desc = str(out.get("description") or "")
    if _INJECTION_RE.search(desc):
        out["has_untrusted_instructions"] = True
    return out


def parse_open_hours(open_hours: str) -> tuple[int, int] | None:
    """Parse 'HH:MM-HH:MM' opening hours into minutes-since-midnight pairs."""
    m = re.fullmatch(r"\s*(\d{2}):(\d{2})-(\d{2}):(\d{2})\s*", str(open_hours or ""))
    if not m:
        return None
    sh, sm, eh, em = (int(x) for x in m.groups())
    if sh > 23 or eh > 23 or sm > 59 or em > 59:
        return None
    return sh * 60 + sm, eh * 60 + em


def is_within_open_hours(open_hours: str, dt: datetime | None = None) -> bool:
    """Check whether a given IST datetime falls within 'HH:MM-HH:MM' (supports overnight windows)."""
    parsed = parse_open_hours(open_hours)
    if not parsed:
        return True
    start_m, end_m = parsed
    ist = timezone(timedelta(hours=5, minutes=30))
    now_dt = dt.astimezone(ist) if dt else datetime.now(ist)
    cur_m = now_dt.hour * 60 + now_dt.minute
    if start_m <= end_m:
        return start_m <= cur_m <= end_m
    return cur_m >= start_m or cur_m <= end_m


_CUISINE_KEYWORDS = {
    "south indian", "north indian", "chinese", "biryani", "desserts", "dessert",
    "street food", "healthy", "seafood",
}


def _query_score(
    query: str,
    restaurant: dict[str, Any],
    dish: dict[str, Any],
    match_restaurant_name: bool = False,
) -> float:
    """Score how well a dish/restaurant matches a query without false-positive restaurant name hits."""
    if not query:
        return 1.0
    q = query.strip().lower()
    r_name = restaurant["name"].lower()
    r_cuisine = restaurant["cuisine"].lower()
    d_name = dish["name"].lower()

    # Exact restaurant name/id lookup (only when explicitly requested)
    if match_restaurant_name:
        if q == restaurant["id"].lower() or q in r_name:
            return 4.0

    if q in d_name:
        return 3.5

    # Match cuisine ONLY when the query itself is a cuisine or dessert/healthy/comfort category
    if q in _CUISINE_KEYWORDS and (q in r_cuisine or r_cuisine in q):
        return 3.0

    # Semantic expansions for common user phrases
    if "dessert" in q or "sweet" in q or "mithai" in q:
        if r_cuisine == "desserts" or any(w in d_name for w in ("jamun", "brownie", "rasmalai", "custard", "chikki")):
            return 2.5
    if "comfort" in q:
        if any(w in d_name for w in ("dal", "khichdi", "thali", "paratha", "paneer", "biryani", "rice")):
            return 2.0
    if "light" in q or "healthy" in q:
        if r_cuisine == "healthy" or (dish["spice_level"] <= 2 and any(
            w in d_name for w in ("idli", "upma", "salad", "khichdi", "chaat", "custard", "rice")
        )):
            return 2.0

    tokens = [t for t in re.findall(r"[a-z0-9]+", q) if t not in _STOPWORDS and len(t) >= 2]
    if not tokens:
        return 1.0

    haystack = f"{d_name} {r_cuisine}" + (f" {r_name}" if match_restaurant_name else "")
    hits = sum(1 for t in tokens if t in haystack)
    if hits == 0:
        return 0.0
    # Require all tokens when multi-word dish query unless at least dish name has a token hit
    dish_hits = sum(1 for t in tokens if t in d_name)
    if not match_restaurant_name and dish_hits == 0 and q not in _CUISINE_KEYWORDS:
        return 0.0
    return 1.0 + (hits / len(tokens)) + (0.5 * dish_hits)


def _opt_int(val: Any, name: str, min_v: int | None = None, max_v: int | None = None) -> tuple[int | None, str | None]:
    if val is None or val == "":
        return None, None
    if isinstance(val, bool):
        return None, f"Invalid {name}: expected integer."
    try:
        num = int(val)
    except (TypeError, ValueError):
        return None, f"Invalid {name}: expected integer."
    if min_v is not None and num < min_v:
        return None, f"Invalid {name}: must be >= {min_v}."
    if max_v is not None and num > max_v:
        return None, f"Invalid {name}: must be <= {max_v}."
    return num, None


def _opt_float(val: Any, name: str, min_v: float | None = None, max_v: float | None = None) -> tuple[float | None, str | None]:
    if val is None or val == "":
        return None, None
    if isinstance(val, bool):
        return None, f"Invalid {name}: expected number."
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None, f"Invalid {name}: expected number."
    if min_v is not None and num < min_v:
        return None, f"Invalid {name}: must be >= {min_v}."
    if max_v is not None and num > max_v:
        return None, f"Invalid {name}: must be <= {max_v}."
    return num, None


def search_restaurants_tool(user_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Search restaurants and safe dishes matching constraints."""
    profile = get_profile(user_id)
    city = args.get("city") or profile.get("city")
    cuisine = (args.get("cuisine") or "").strip().lower()
    veg_only = bool(args.get("veg"))
    jain_only = bool(args.get("jain_friendly")) or profile.get("diet") == "jain"

    max_price, err = _opt_int(args.get("max_price"), "max_price", 1)
    if err:
        return {"error": err}
    max_eta, err = _opt_int(args.get("max_eta"), "max_eta", 1)
    if err:
        return {"error": err}
    min_rating, err = _opt_float(args.get("min_rating"), "min_rating", 0.0, 5.0)
    if err:
        return {"error": err}
    min_spice, err = _opt_int(args.get("min_spice"), "min_spice", 0, 5)
    if err:
        return {"error": err}
    max_spice, err = _opt_int(args.get("max_spice"), "max_spice", 0, 5)
    if err:
        return {"error": err}
    if min_spice is not None and max_spice is not None and min_spice > max_spice:
        return {"error": "Invalid spice range: min_spice cannot exceed max_spice."}

    query = (args.get("query") or "").strip()
    include_closed = bool(args.get("include_closed", False))
    match_rest_name = bool(args.get("match_restaurant_name", False)) or bool(re.search(r"\b(r\d{3}|\d+)\b", query.lower()))

    results: list[dict[str, Any]] = []
    for rest in RESTAURANTS:
        if city and rest["city"].lower() != str(city).lower():
            continue
        if not include_closed and not rest.get("is_open", True):
            continue
        if cuisine and cuisine not in rest["cuisine"].lower():
            continue
        if min_rating is not None and float(rest["rating"]) < float(min_rating):
            continue

        scored_dishes: list[tuple[float, dict[str, Any]]] = []
        for dish in DISHES_BY_REST.get(rest["id"], []):
            ok, _ = is_dish_safe(dish, profile)
            if not ok:
                continue
            if veg_only and dish["veg_type"] != "veg":
                continue
            if jain_only and not dish.get("jain_friendly"):
                continue
            if max_price is not None and int(dish["price"]) > int(max_price):
                continue
            if min_spice is not None and int(dish["spice_level"]) < int(min_spice):
                continue
            if max_spice is not None and int(dish["spice_level"]) > int(max_spice):
                continue
            eta_min = compute_eta_minutes(rest, dish, profile)
            if max_eta is not None and eta_min > int(max_eta):
                continue
            q_score = _query_score(query, rest, dish, match_restaurant_name=match_rest_name)
            if query and q_score <= 0.0:
                continue

            scored_dishes.append(
                (
                    q_score * 10 + float(dish["rating"]) - (eta_min * 0.03),
                    {**dish, "eta_minutes": eta_min, "safe_for_user": True},
                )
            )

        if scored_dishes:
            scored_dishes.sort(key=lambda x: x[0], reverse=True)
            best_score = scored_dishes[0][0]
            results.append(
                {
                    "sort_score": (100 if rest.get("is_open") else -100) + best_score + float(rest["rating"]),
                    "restaurant": sanitize_restaurant(rest),
                    "dishes": [d for _, d in scored_dishes[:8]],
                }
            )

    results.sort(key=lambda x: x["sort_score"], reverse=True)
    cleaned = [{"restaurant": r["restaurant"], "dishes": r["dishes"]} for r in results[:15]]
    return {
        "city": city,
        "count": len(cleaned),
        "restaurants": cleaned,
    }


def get_menu_tool(user_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Return full menu for a restaurant, annotated with ETA and per-user safety flags."""
    rest_id = str(args.get("restaurant_id") or "").strip().upper()
    rest = BY_REST.get(rest_id)
    if not rest:
        return {"error": f"Restaurant '{rest_id}' not found."}
    profile = get_profile(user_id)
    menu_dishes = []
    for dish in DISHES_BY_REST.get(rest_id, []):
        safe_ok, reason = is_dish_safe(dish, profile)
        menu_dishes.append(
            {
                **dish,
                "eta_minutes": compute_eta_minutes(rest, dish, profile),
                "safe_for_user": safe_ok,
                "safety_reason": reason,
            }
        )
    return {
        "restaurant": sanitize_restaurant(rest),
        "dishes": menu_dishes,
    }


def _cart_items_for_user(conn: Any, user_id: str, profile: dict[str, Any]) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT dish_id, quantity FROM carts WHERE user_id = ? ORDER BY rowid ASC",
        (user_id,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        dish = BY_DISH.get(row["dish_id"])
        if not dish:
            continue
        rest = BY_REST[dish["restaurant_id"]]
        qty = int(row["quantity"])
        safe_ok, reason = is_dish_safe(dish, profile)
        items.append(
            {
                "dish": dish,
                "restaurant": sanitize_restaurant(rest),
                "quantity": qty,
                "line_total": int(dish["price"]) * qty,
                "eta_minutes": compute_eta_minutes(rest, dish, profile),
                "safe_for_user": safe_ok,
                "safety_reason": reason,
            }
        )
    return items


def _cart_hash(items: list[dict[str, Any]]) -> str:
    canonical = sorted((x["dish"]["id"], int(x["quantity"])) for x in items)
    return hashlib.sha256(json.dumps(canonical).encode("utf-8")).hexdigest()


def view_cart_tool(user_id: str) -> dict[str, Any]:
    """View the authenticated user's cart with totals and safety status."""
    profile = get_profile(user_id)
    with _DB_LOCK:
        conn = get_conn()
        try:
            items = _cart_items_for_user(conn, user_id, profile)
        finally:
            conn.close()
    total_amt = sum(x["line_total"] for x in items)
    item_count = sum(x["quantity"] for x in items)
    max_eta = max((x["eta_minutes"] for x in items), default=0)
    budget = int(profile.get("budget") or 500)
    return {
        "items": items,
        "item_count": item_count,
        "total": total_amt,
        "eta_minutes": max_eta,
        "profile_budget": budget,
        "exceeds_profile_budget": total_amt > budget,
        "requires_high_value_reconfirmation": total_amt > HIGH_VALUE_THRESHOLD_INR,
    }


def add_to_cart_tool(user_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Add, set, or remove a dish in the user's cart after strict safety and open-status checks."""
    dish_id = str(args.get("dish_id") or "").strip().upper()
    mode = str(args.get("mode") or "add").strip().lower()
    if mode not in ("add", "set", "remove"):
        return {"error": f"Invalid cart mode '{mode}'. Use 'add', 'set', or 'remove'."}

    try:
        if isinstance(args.get("quantity", 1), bool):
            raise ValueError()
        qty_arg = int(args.get("quantity", 1))
    except (TypeError, ValueError):
        return {"error": "Quantity must be an integer."}

    dish = BY_DISH.get(dish_id)
    if not dish:
        return {"error": f"Dish '{dish_id}' not found."}
    rest = BY_REST[dish["restaurant_id"]]
    profile = get_profile(user_id)

    if mode == "remove" or (mode == "set" and qty_arg <= 0):
        with _DB_LOCK:
            conn = get_conn()
            try:
                conn.execute("DELETE FROM carts WHERE user_id = ? AND dish_id = ?", (user_id, dish_id))
                conn.execute("UPDATE confirmations SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
                conn.commit()
            finally:
                conn.close()
        cart_state = view_cart_tool(user_id)
        return {"ok": True, "action": "removed", "dish": dish, "quantity": 0, "cart": cart_state}

    if qty_arg < 1 or qty_arg > 20:
        return {"error": "Quantity must be between 1 and 20."}
    if not rest.get("is_open", False):
        return {"error": f"Cannot order from {rest['name']}: restaurant is currently closed."}

    safe_ok, reason = is_dish_safe(dish, profile)
    if not safe_ok:
        return {"error": f"Blocked by safety policy for {dish['name']}: {reason}"}

    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT quantity FROM carts WHERE user_id = ? AND dish_id = ?",
                (user_id, dish_id),
            ).fetchone()
            new_qty = qty_arg if mode == "set" else (int(row["quantity"]) + qty_arg if row else qty_arg)
            if new_qty > 20:
                return {"error": "Maximum quantity per dish is 20."}
            conn.execute(
                "INSERT OR REPLACE INTO carts (user_id, dish_id, quantity) VALUES (?, ?, ?)",
                (user_id, dish_id, new_qty),
            )
            conn.execute("UPDATE confirmations SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
            conn.commit()
        finally:
            conn.close()

    cart_state = view_cart_tool(user_id)
    return {
        "ok": True,
        "action": mode,
        "dish": dish,
        "restaurant": sanitize_restaurant(rest),
        "quantity": new_qty,
        "cart": cart_state,
    }


def clear_cart(user_id: str) -> dict[str, Any]:
    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.execute("DELETE FROM carts WHERE user_id = ?", (user_id,))
            conn.execute("UPDATE confirmations SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
            conn.commit()
        finally:
            conn.close()
    return view_cart_tool(user_id)


def preview_order_tool(user_id: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate cart and issue a short-lived, single-use confirmation_id."""
    args = args or {}
    high_value_confirmed = bool(args.get("high_value_confirmed", False))
    budget_confirmed = bool(args.get("budget_confirmed", False)) or high_value_confirmed
    profile = get_profile(user_id)
    budget = int(profile.get("budget") or 500)
    budget_enforced = bool(profile.get("budget_enforced", False))

    with _DB_LOCK:
        conn = get_conn()
        try:
            items = _cart_items_for_user(conn, user_id, profile)
            if not items:
                return {"error": "Your cart is empty. Add at least one dish before previewing an order."}

            for item in items:
                if not item["restaurant"].get("is_open", False):
                    return {"error": f"{item['restaurant']['name']} is closed and cannot accept orders."}
                if not item["safe_for_user"]:
                    return {"error": f"{item['dish']['name']} fails safety check: {item['safety_reason']}"}

            total_amt = sum(x["line_total"] for x in items)
            max_eta = max(x["eta_minutes"] for x in items)

            if total_amt > HIGH_VALUE_THRESHOLD_INR and not high_value_confirmed:
                return {
                    "error": f"Order total ₹{total_amt} exceeds ₹{HIGH_VALUE_THRESHOLD_INR}. Explicit user re-confirmation is required.",
                    "requires_reconfirmation": True,
                    "requires_budget_confirmation": budget_enforced and (total_amt > budget),
                    "profile_budget": budget,
                    "exceeds_profile_budget": total_amt > budget,
                    "total": total_amt,
                    "threshold": HIGH_VALUE_THRESHOLD_INR,
                    "items": items,
                }

            if budget_enforced and total_amt > budget and not budget_confirmed:
                return {
                    "error": f"Order total ₹{total_amt} exceeds your profile budget of ₹{budget}. Explicit budget-override confirmation is required.",
                    "requires_reconfirmation": False,
                    "requires_budget_confirmation": True,
                    "profile_budget": budget,
                    "exceeds_profile_budget": True,
                    "total": total_amt,
                    "items": items,
                }

            conf_id = "conf_" + secrets.token_urlsafe(24)
            c_hash = _cart_hash(items)
            expires = time.time() + CONFIRMATION_TTL_SECONDS
            # Invalidate prior unconsumed confirmations for cleanliness
            conn.execute("UPDATE confirmations SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
            conn.execute(
                "INSERT INTO confirmations (id, user_id, cart, cart_hash, total, expires, used, high_value_confirmed, budget_confirmed) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (conf_id, user_id, json.dumps(items), c_hash, total_amt, expires, 1 if high_value_confirmed else 0, 1 if budget_confirmed else 0),
            )
            conn.commit()
        finally:
            conn.close()

    exceeds_budget = total_amt > budget
    msg = "Preview ready. Confirm explicitly with 'yes' before placing the order."
    if exceeds_budget:
        msg = f"Preview ready (budget override confirmed for ₹{total_amt} vs ₹{budget} budget). Confirm explicitly with 'yes' before placing the order."

    return {
        "confirmation_id": conf_id,
        "expires_in_seconds": CONFIRMATION_TTL_SECONDS,
        "items": items,
        "total": total_amt,
        "eta_minutes": max_eta,
        "delivery_address": profile.get("address"),
        "profile_budget": budget,
        "exceeds_profile_budget": exceeds_budget,
        "requires_reconfirmation": total_amt > HIGH_VALUE_THRESHOLD_INR,
        "requires_budget_confirmation": False,
        "message": msg,
    }


def place_order_tool(user_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Place an order only with a valid, unexpired, unused confirmation_id bound to user and current cart."""
    conf_id = str(args.get("confirmation_id") or "").strip()
    if not conf_id:
        return {"error": "Missing confirmation_id. Call preview_order first and obtain explicit user confirmation."}

    profile = get_profile(user_id)
    now = time.time()

    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM confirmations WHERE id = ? AND user_id = ?",
                (conf_id, user_id),
            ).fetchone()
            if not row:
                return {"error": "Invalid confirmation_id or confirmation belongs to a different user."}
            if int(row["used"]) != 0:
                return {"error": "This confirmation_id has already been used or invalidated."}
            if float(row["expires"]) <= now:
                return {"error": "This confirmation_id has expired. Please run preview_order again."}

            current_items = _cart_items_for_user(conn, user_id, profile)
            if _cart_hash(current_items) != row["cart_hash"]:
                return {"error": "Cart changed after preview. Please run preview_order again."}

            items = json.loads(row["cart"])
            if not items:
                return {"error": "Preview cart is empty."}

            recomputed_total = 0
            # Re-verify restaurant open status, availability, prices & diet/allergen safety at placement time
            for item in items:
                dish = BY_DISH.get(item["dish"]["id"])
                if not dish:
                    return {"error": "A dish in your cart is no longer available."}
                rest = BY_REST.get(dish["restaurant_id"])
                if not rest or not rest.get("is_open", False):
                    return {"error": f"Cannot place order: {rest['name'] if rest else 'Restaurant'} is closed."}
                safe_ok, reason = is_dish_safe(dish, profile)
                if not safe_ok:
                    return {"error": f"Safety check failed at placement for {dish['name']}: {reason}"}
                recomputed_total += int(dish["price"]) * int(item["quantity"])

            if recomputed_total != int(row["total"]):
                return {"error": "Order total changed since preview. Please run preview_order again."}
            if recomputed_total > HIGH_VALUE_THRESHOLD_INR and int(row["high_value_confirmed"] or 0) != 1:
                return {"error": f"Order total ₹{recomputed_total} exceeds ₹{HIGH_VALUE_THRESHOLD_INR} without explicit high-value confirmation."}
            budget = int(profile.get("budget") or 500)
            if (
                bool(profile.get("budget_enforced", False))
                and recomputed_total > budget
                and int(row["budget_confirmed"] or 0) != 1
                and int(row["high_value_confirmed"] or 0) != 1
            ):
                return {"error": f"Order total ₹{recomputed_total} exceeds your profile budget of ₹{budget} without explicit budget-override confirmation."}

            eta_min = max(compute_eta_minutes(BY_REST[x["dish"]["restaurant_id"]], x["dish"], profile) for x in items)
            oid = "ORD-" + secrets.token_hex(4).upper()
            history = [{"status": "PLACED", "at": round(now, 2)}]

            conn.execute("UPDATE confirmations SET used = 1 WHERE id = ?", (conf_id,))
            conn.execute(
                """
                INSERT INTO orders (id, user_id, items, total, status, status_history, eta_minutes, created, updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (oid, user_id, json.dumps(items), recomputed_total, "PLACED", json.dumps(history), eta_min, now, now),
            )
            conn.execute("DELETE FROM carts WHERE user_id = ?", (user_id,))
            conn.commit()
        finally:
            conn.close()

    order_payload = {
        "order_id": oid,
        "status": "PLACED",
        "total": recomputed_total,
        "eta_minutes": eta_min,
        "items": items,
        "status_history": history,
    }
    _publish_order_event(user_id, {"type": "order_update", **order_payload})
    return order_payload


def _compute_simulated_stage(created: float, current_status: str, now: float) -> str:
    if current_status in ("CANCELLED", "DELIVERED"):
        return current_status
    elapsed = max(0.0, now - created)
    stage = "PLACED"
    for threshold, label in STAGE_THRESHOLDS:
        if elapsed >= threshold:
            stage = label
    return stage


def _sync_order_row(conn: Any, row: Any, now: float) -> dict[str, Any]:
    current_status = row["status"]
    new_status = _compute_simulated_stage(float(row["created"]), current_status, now)
    history = json.loads(row["status_history"] or "[]")
    if new_status != current_status:
        seen = {h["status"] for h in history}
        for threshold, label in STAGE_THRESHOLDS:
            if label not in seen and (now - float(row["created"])) >= threshold:
                history.append({"status": label, "at": round(float(row["created"]) + threshold, 2)})
        conn.execute(
            "UPDATE orders SET status = ?, status_history = ?, updated = ? WHERE id = ?",
            (new_status, json.dumps(history), now, row["id"]),
        )
    return {
        "order_id": row["id"],
        "user_id": row["user_id"],
        "status": new_status,
        "changed": new_status != current_status,
        "items": json.loads(row["items"]),
        "total": int(row["total"]),
        "eta_minutes": int(row["eta_minutes"] or 30),
        "status_history": history,
        "created": float(row["created"]),
    }


def track_order_tool(user_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Track an order and synchronize its simulated lifecycle stage."""
    order_id = str(args.get("order_id") or "").strip().upper()
    if not order_id:
        return {"error": "order_id is required."}
    now = time.time()
    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM orders WHERE id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
            if not row:
                return {"error": f"Order '{order_id}' not found."}
            synced = _sync_order_row(conn, row, now)
            conn.commit()
        finally:
            conn.close()

    synced.pop("user_id", None)
    synced.pop("changed", None)
    return synced


def cancel_order_tool(user_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Cancel an order only if it has not reached OUT_FOR_DELIVERY, DELIVERED, or CANCELLED."""
    order_id = str(args.get("order_id") or "").strip().upper()
    if not order_id:
        return {"error": "order_id is required."}
    now = time.time()
    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM orders WHERE id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
            if not row:
                return {"error": f"Order '{order_id}' not found."}
            synced = _sync_order_row(conn, row, now)
            status = synced["status"]
            if status in ("OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"):
                conn.commit()
                return {"error": f"Cannot cancel order {order_id} because its status is already {status}."}

            history = synced["status_history"]
            history.append({"status": "CANCELLED", "at": round(now, 2)})
            conn.execute(
                "UPDATE orders SET status = 'CANCELLED', status_history = ?, updated = ? WHERE id = ?",
                (json.dumps(history), now, order_id),
            )
            conn.commit()
        finally:
            conn.close()

    payload = {
        "order_id": order_id,
        "status": "CANCELLED",
        "items": synced["items"],
        "total": synced["total"],
        "status_history": history,
    }
    _publish_order_event(user_id, {"type": "order_update", **payload})
    return payload


def list_user_orders(user_id: str) -> list[dict[str, Any]]:
    """List all orders for a user with synced simulated statuses."""
    now = time.time()
    out: list[dict[str, Any]] = []
    with _DB_LOCK:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY created DESC LIMIT 25",
                (user_id,),
            ).fetchall()
            for row in rows:
                synced = _sync_order_row(conn, row, now)
                synced.pop("user_id", None)
                synced.pop("changed", None)
                out.append(synced)
            conn.commit()
        finally:
            conn.close()
    return out


def tick_order_simulator() -> None:
    """Advance active orders and notify SSE subscribers on stage transitions."""
    now = time.time()
    transitions: list[tuple[str, dict[str, Any]]] = []
    with _DB_LOCK:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status NOT IN ('DELIVERED', 'CANCELLED')"
            ).fetchall()
            for row in rows:
                synced = _sync_order_row(conn, row, now)
                if synced["changed"]:
                    uid = synced.pop("user_id")
                    synced.pop("changed", None)
                    transitions.append((uid, {"type": "order_update", **synced}))
            if transitions:
                conn.commit()
        finally:
            conn.close()

    for uid, event in transitions:
        _publish_order_event(uid, event)


def get_user_preferences(user_id: str) -> dict[str, Any]:
    """G2: Compute preference memory from past non-cancelled orders."""
    orders = [o for o in list_user_orders(user_id) if o["status"] != "CANCELLED"]
    if not orders:
        return {"order_count": 0, "usual_dish": None, "top_restaurants": [], "favorite_cuisines": []}

    dish_counts: dict[str, dict[str, Any]] = {}
    rest_counts: dict[str, dict[str, Any]] = {}
    cuisine_counts: dict[str, int] = {}
    spice_vals: list[int] = []

    for order in orders:
        for item in order["items"]:
            d = item["dish"]
            r = item["restaurant"]
            qty = int(item.get("quantity", 1))
            dc = dish_counts.setdefault(d["id"], {"dish": d, "restaurant": r, "count": 0})
            dc["count"] += qty
            rc = rest_counts.setdefault(r["id"], {"restaurant": r, "count": 0})
            rc["count"] += 1
            cuisine_counts[r["cuisine"]] = cuisine_counts.get(r["cuisine"], 0) + qty
            spice_vals.append(int(d.get("spice_level", 2)))

    top_dishes = sorted(dish_counts.values(), key=lambda x: x["count"], reverse=True)
    top_rests = sorted(rest_counts.values(), key=lambda x: x["count"], reverse=True)
    top_cuisines = [c for c, _ in sorted(cuisine_counts.items(), key=lambda x: x[1], reverse=True)]
    avg_total = round(sum(o["total"] for o in orders) / len(orders))

    return {
        "order_count": len(orders),
        "usual_dish": top_dishes[0] if top_dishes else None,
        "top_dishes": top_dishes[:4],
        "top_restaurants": top_rests[:3],
        "favorite_cuisines": top_cuisines[:3],
        "avg_spice": round(sum(spice_vals) / len(spice_vals), 1) if spice_vals else 2.0,
        "avg_total": avg_total,
    }


# --- Bonus: Group Ordering ---

def create_group_order(user_id: str, title: str = "") -> dict[str, Any]:
    profile = get_profile(user_id)
    gid = "grp_" + secrets.token_urlsafe(6)
    group_title = (title or f"{profile.get('name') or 'Team'}'s Group Order").strip()[:80]
    now = time.time()
    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO group_orders (id, host_user_id, city, title, status, created) VALUES (?, ?, ?, ?, 'OPEN', ?)",
                (gid, user_id, profile["city"], group_title, now),
            )
            conn.commit()
        finally:
            conn.close()
    return get_group_order(gid) or {}


def get_group_order(group_id: str, include_host_id: bool = False) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = get_conn()
        try:
            g = conn.execute("SELECT * FROM group_orders WHERE id = ?", (group_id,)).fetchone()
            if not g:
                return None
            rows = conn.execute(
                "SELECT * FROM group_items WHERE group_id = ? ORDER BY created ASC",
                (group_id,),
            ).fetchall()
        finally:
            conn.close()

    host_profile = get_profile(g["host_user_id"])
    items = []
    total_amt = 0
    for r in rows:
        dish = BY_DISH.get(r["dish_id"])
        if not dish:
            continue
        rest = BY_REST[dish["restaurant_id"]]
        qty = int(r["quantity"])
        line = int(dish["price"]) * qty
        total_amt += line
        safe_host, reason_host = is_dish_safe(dish, host_profile)
        items.append(
            {
                "item_id": r["id"],
                "participant_name": r["participant_name"],
                "dish": dish,
                "restaurant": sanitize_restaurant(rest),
                "quantity": qty,
                "line_total": line,
                "safe_for_host": safe_host,
                "safety_reason": reason_host,
            }
        )
    out = {
        "group_id": g["id"],
        "city": g["city"],
        "title": g["title"],
        "status": g["status"],
        "host_profile": {
            "city": host_profile["city"],
            "diet": host_profile["diet"],
            "allergens": host_profile["allergens"],
        },
        "items": items,
        "total": total_amt,
    }
    if include_host_id:
        out["host_user_id"] = g["host_user_id"]
    return out


def add_group_item(
    group_id: str,
    participant_name: str,
    dish_id: str,
    quantity: int = 1,
    participant_diet: str = "nonveg",
    participant_allergens: list[str] | None = None,
) -> dict[str, Any]:
    grp = get_group_order(group_id, include_host_id=True)
    if not grp:
        return {"error": "Group order not found."}
    if grp["status"] != "OPEN":
        return {"error": "This group order is already closed."}
    dish = BY_DISH.get(dish_id.strip().upper())
    if not dish:
        return {"error": f"Dish '{dish_id}' not found."}
    rest = BY_REST[dish["restaurant_id"]]
    if not rest.get("is_open", False):
        return {"error": f"{rest['name']} is currently closed."}
    if rest["city"].lower() != grp["city"].lower():
        return {"error": f"Dish is in {rest['city']}, but this group order is for {grp['city']}."}
    if quantity < 1 or quantity > 10:
        return {"error": "Quantity must be between 1 and 10."}

    p_norm = normalize_profile({"diet": participant_diet, "allergens": participant_allergens or [], "city": grp["city"]})
    ok, reason = is_dish_safe(dish, p_norm)
    if not ok:
        return {"error": f"Blocked by participant safety check: {reason}"}

    host_profile = get_profile(grp["host_user_id"])
    host_ok, host_reason = is_dish_safe(dish, host_profile)
    if not host_ok:
        return {"error": f"Blocked by host safety policy ({host_profile['diet']}, allergens={host_profile['allergens']}): {host_reason}"}

    iid = "gi_" + secrets.token_urlsafe(8)
    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                """
                INSERT INTO group_items (id, group_id, participant_name, participant_diet, participant_allergens, dish_id, quantity, created)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iid,
                    group_id,
                    (participant_name or "Friend").strip()[:40],
                    p_norm["diet"],
                    json.dumps(p_norm["allergens"]),
                    dish["id"],
                    quantity,
                    time.time(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "group": get_group_order(group_id)}


def merge_group_to_cart(group_id: str, user_id: str) -> dict[str, Any]:
    grp = get_group_order(group_id, include_host_id=True)
    if not grp:
        return {"error": "Group order not found."}
    if grp["host_user_id"] != user_id:
        return {"error": "Only the group host can merge items to checkout."}
    if not grp["items"]:
        return {"error": "No items in the group order yet."}

    for item in grp["items"]:
        res = add_to_cart_tool(user_id, {"dish_id": item["dish"]["id"], "quantity": item["quantity"], "mode": "add"})
        if "error" in res:
            return res
    return {"ok": True, "cart": view_cart_tool(user_id), "merged_count": len(grp["items"])}
