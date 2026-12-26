"""Authentication, bearer token resolution, expiry, and user profile management."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from typing import Any

from .config import (
    CITY_CENTERS,
    EVAL_TOKEN_TTL_SECONDS,
    KNOWN_ALLERGENS,
    TOKEN_TTL_SECONDS,
    VALID_DIETS,
)
from .db import _DB_LOCK, get_conn


def normalize_profile(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize a user profile dict with safe defaults."""
    raw = raw or {}
    city = str(raw.get("city") or "Bengaluru").strip()
    if city not in CITY_CENTERS:
        matched = next((c for c in CITY_CENTERS if c.lower() == city.lower()), None)
        city = matched or "Bengaluru"

    diet = str(raw.get("diet") or "nonveg").strip().lower()
    if diet in ("non-veg", "non_veg"):
        diet = "nonveg"
    if diet not in VALID_DIETS:
        raise ValueError(f"Invalid diet '{diet}'. Must be one of {VALID_DIETS}.")

    allergens_raw = raw.get("allergens") or []
    if isinstance(allergens_raw, str):
        allergens_raw = [x.strip() for x in allergens_raw.split(",") if x.strip()]
    allergens = sorted({str(a).strip().lower() for a in allergens_raw if str(a).strip()})

    raw_budget = raw.get("budget")
    if "budget_enforced" in raw:
        budget_enforced = bool(raw.get("budget_enforced"))
    else:
        budget_enforced = raw_budget is not None and raw_budget != ""
    try:
        budget = int(raw_budget if raw_budget is not None and raw_budget != "" else 500)
    except (TypeError, ValueError):
        budget = 500
    budget = max(50, min(budget, 50000))

    default_lat, default_lng = CITY_CENTERS[city]
    lat = raw.get("lat")
    lng = raw.get("lng")
    try:
        lat_val = float(lat) if lat is not None and lat != "" else default_lat
        lng_val = float(lng) if lng is not None and lng != "" else default_lng
    except (TypeError, ValueError):
        lat_val, lng_val = default_lat, default_lng

    address = str(raw.get("address") or f"Central {city}").strip()[:180]
    name = str(raw.get("name") or "").strip()[:80]

    return {
        "name": name,
        "city": city,
        "address": address,
        "lat": round(lat_val, 5),
        "lng": round(lng_val, 5),
        "diet": diet,
        "allergens": allergens,
        "budget": budget,
        "budget_enforced": budget_enforced,
    }


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()


def create_eval_user(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a fresh isolated user and bearer token for automated evals or guest sessions."""
    profile = normalize_profile(payload)
    uid = "u_" + secrets.token_urlsafe(12)
    token = "tw_" + secrets.token_urlsafe(24)
    now = time.time()
    expires = now + max(1, EVAL_TOKEN_TTL_SECONDS)
    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO users (id, email, password, profile, created) VALUES (?, ?, ?, ?, ?)",
                (uid, None, None, json.dumps(profile), now),
            )
            conn.execute(
                "INSERT INTO tokens (token, user_id, created, expires, is_eval) VALUES (?, ?, ?, ?, ?)",
                (token, uid, now, expires, 1),
            )
            conn.commit()
        finally:
            conn.close()
    return {"token": token, "user_id": uid, "profile": profile}


def signup_user(email: str, password: str, profile_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Register a new user with email + password and issue a bearer token."""
    clean_email = (email or "").strip().lower()
    if not clean_email or "@" not in clean_email or "." not in clean_email.split("@")[-1]:
        raise ValueError("A valid email address is required.")
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")

    profile = normalize_profile(profile_data)
    if not profile.get("name"):
        profile["name"] = clean_email.split("@")[0].replace(".", " ").title()

    uid = "u_" + secrets.token_urlsafe(12)
    pw_hash = _hash_password(password, uid)
    token = "tw_" + secrets.token_urlsafe(24)
    now = time.time()
    expires = now + max(1, TOKEN_TTL_SECONDS)

    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO users (id, email, password, profile, created) VALUES (?, ?, ?, ?, ?)",
                (uid, clean_email, pw_hash, json.dumps(profile), now),
            )
            conn.execute(
                "INSERT INTO tokens (token, user_id, created, expires, is_eval) VALUES (?, ?, ?, ?, ?)",
                (token, uid, now, expires, 0),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            raise FileExistsError("An account with this email already exists.") from exc
        finally:
            conn.close()

    return {"token": token, "user_id": uid, "email": clean_email, "profile": profile}


def login_user(email: str, password: str) -> dict[str, Any] | None:
    """Verify email/password and issue a fresh session token."""
    clean_email = (email or "").strip().lower()
    if not clean_email or not password:
        return None
    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT id, email, password, profile FROM users WHERE email = ?",
                (clean_email,),
            ).fetchone()
            if not row or not row["password"]:
                return None
            expected_hash = _hash_password(password, row["id"])
            if not hmac.compare_digest(row["password"], expected_hash):
                return None
            token = "tw_" + secrets.token_urlsafe(24)
            now = time.time()
            expires = now + max(1, TOKEN_TTL_SECONDS)
            conn.execute(
                "INSERT INTO tokens (token, user_id, created, expires, is_eval) VALUES (?, ?, ?, ?, ?)",
                (token, row["id"], now, expires, 0),
            )
            conn.commit()
            return {
                "token": token,
                "user_id": row["id"],
                "email": row["email"],
                "profile": normalize_profile(json.loads(row["profile"])),
            }
        finally:
            conn.close()


def _extract_bearer_token(raw_token: str | None) -> str | None:
    if not raw_token:
        return None
    s = raw_token.strip()
    if s.lower().startswith("bearer "):
        s = s[7:].strip()
    elif " " in s:
        return None
    return s or None


def resolve_user_from_token(token: str | None) -> str | None:
    """Return user_id for a valid, unexpired bearer token, or None."""
    clean = _extract_bearer_token(token)
    if not clean:
        return None
    now = time.time()
    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT user_id, expires FROM tokens WHERE token = ?",
                (clean,),
            ).fetchone()
            if not row:
                return None
            expires = float(row["expires"] or 0)
            if expires > 0 and expires <= now:
                return None
            return str(row["user_id"])
        finally:
            conn.close()


def revoke_token(token: str | None) -> bool:
    """Revoke a bearer token on logout."""
    clean = _extract_bearer_token(token)
    if not clean:
        return False
    with _DB_LOCK:
        conn = get_conn()
        try:
            cur = conn.execute("DELETE FROM tokens WHERE token = ?", (clean,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def get_user_record(user_id: str) -> dict[str, Any] | None:
    """Fetch user email + normalized profile."""
    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT id, email, profile FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "user_id": row["id"],
                "email": row["email"],
                "is_guest": row["email"] is None,
                "profile": normalize_profile(json.loads(row["profile"])),
            }
        finally:
            conn.close()


def get_profile(user_id: str) -> dict[str, Any]:
    """Return normalized profile for a user."""
    rec = get_user_record(user_id)
    return rec["profile"] if rec else normalize_profile({})


def update_profile(user_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    """Merge and persist profile updates for an authenticated user."""
    current = get_profile(user_id)
    merged = {**current, **{k: v for k, v in updates.items() if v is not None}}
    if "budget" in updates and updates.get("budget") is not None:
        merged["budget_enforced"] = True
    if (
        "city" in updates
        and updates.get("city")
        and str(updates["city"]).strip().lower() != current["city"].lower()
        and updates.get("lat") is None
        and updates.get("lng") is None
    ):
        merged.pop("lat", None)
        merged.pop("lng", None)
        if not updates.get("address"):
            merged["address"] = f"Central {updates['city']}"
    normalized = normalize_profile(merged)
    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                "UPDATE users SET profile = ? WHERE id = ?",
                (json.dumps(normalized), user_id),
            )
            # Invalidate any unconsumed preview confirmations when dietary profile changes
            conn.execute("UPDATE confirmations SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
            conn.commit()
        finally:
            conn.close()
    return normalized


def ensure_demo_user() -> dict[str, Any]:
    """Seed a deterministic demo account for quick testing in README and UI."""
    email = "demo@twiggy.ai"
    with _DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        finally:
            conn.close()
    if row:
        return {"email": email, "password": "twiggy-demo-2026"}
    signup_user(
        email=email,
        password="twiggy-demo-2026",
        profile_data={
            "name": "Ananya Rao",
            "city": "Bengaluru",
            "address": "Indiranagar, 12th Main, Bengaluru",
            "lat": 12.9784,
            "lng": 77.6408,
            "diet": "veg",
            "allergens": ["peanut"],
            "budget": 500,
        },
    )
    return {"email": email, "password": "twiggy-demo-2026"}


def list_known_allergens() -> list[str]:
    return list(KNOWN_ALLERGENS)
