"""FastAPI application: REST API, Streamable HTTP MCP server, SSE chat, and live order streaming."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .agent import run_agent_turn, stream_agent_turn
from .auth import (
    create_eval_user,
    ensure_demo_user,
    get_profile,
    get_user_record,
    list_known_allergens,
    login_user,
    resolve_user_from_token,
    revoke_token,
    signup_user,
    update_profile,
)
from .commerce import (
    add_group_item,
    add_to_cart_tool,
    cancel_order_tool,
    clear_cart,
    compute_eta_minutes,
    create_group_order,
    get_group_order,
    get_menu_tool,
    get_user_preferences,
    is_dish_safe,
    list_user_orders,
    merge_group_to_cart,
    place_order_tool,
    preview_order_tool,
    sanitize_restaurant,
    set_event_loop,
    subscribe_orders,
    tick_order_simulator,
    track_order_tool,
    unsubscribe_orders,
    view_cart_tool,
)
from .config import CITY_AREAS, CITY_CENTERS, CORS_ORIGINS, VALID_DIETS, WEB_DIR, get_time_and_weather_context
from .db import BY_REST, DISHES, DISHES_BY_REST, RESTAURANTS, init_db_and_catalog
from .mcp_server import MCP_TOOLS, close_mcp_session, handle_mcp_jsonrpc, validate_mcp_session


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db_and_catalog()
    ensure_demo_user()
    set_event_loop(asyncio.get_running_loop())

    stop_event = asyncio.Event()

    async def simulator_loop():
        while not stop_event.is_set():
            try:
                tick_order_simulator()
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    sim_task = asyncio.create_task(simulator_loop())
    try:
        yield
    finally:
        stop_event.set()
        sim_task.cancel()


app = FastAPI(title="Twiggy Genie", version="2.0.0", lifespan=lifespan)


@app.exception_handler(sqlite3.Error)
async def sqlite_exception_handler(_request: Request, _exc: sqlite3.Error) -> JSONResponse:
    return JSONResponse({"error": "Database temporarily unavailable."}, status_code=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials="*" not in CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)


def _require_user(authorization: str | None, query_token: str | None = None) -> str:
    uid = resolve_user_from_token(authorization or query_token)
    if not uid:
        raise HTTPException(status_code=401, detail="Valid Bearer token required.")
    return uid


# --- Health & Context ---

@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "restaurants": len(RESTAURANTS),
        "dishes": len(DISHES),
        "cities": list(CITY_CENTERS.keys()),
    }


@app.get("/api/context")
def context(city: str = Query(default="Bengaluru")) -> dict[str, Any]:
    if city not in CITY_CENTERS:
        city = "Bengaluru"
    return {
        **get_time_and_weather_context(city),
        "cities": list(CITY_CENTERS.keys()),
        "areas": CITY_AREAS.get(city, []),
        "diets": list(VALID_DIETS),
        "known_allergens": list_known_allergens(),
        "demo_account": {"email": "demo@twiggy.ai", "password": "twiggy-demo-2026"},
    }


# --- Auth & Profile (M1) ---

@app.post("/api/eval/token")
async def eval_token(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    try:
        res = create_eval_user(payload if isinstance(payload, dict) else {})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"token": res["token"], "profile": res["profile"]})


@app.post("/api/signup")
async def signup(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    try:
        res = signup_user(
            email=payload.get("email", ""),
            password=payload.get("password", ""),
            profile_data=payload.get("profile") or payload,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except FileExistsError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse(res, status_code=201)


@app.post("/api/login")
async def login(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    res = login_user(payload.get("email", ""), payload.get("password", ""))
    if not res:
        return JSONResponse({"error": "Invalid email or password."}, status_code=401)
    return JSONResponse(res)


@app.post("/api/logout")
def logout(authorization: str | None = Header(default=None)) -> JSONResponse:
    _require_user(authorization)
    revoke_token(authorization)
    return JSONResponse({"ok": True})


@app.get("/api/profile")
def read_profile(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    uid = _require_user(authorization)
    rec = get_user_record(uid)
    if not rec:
        raise HTTPException(status_code=404, detail="User not found.")
    return rec


@app.put("/api/profile")
async def write_profile(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    try:
        updated = update_profile(uid, payload if isinstance(payload, dict) else {})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "profile": updated})


# --- Explore Catalog, Orders, Preferences & Cart Helpers ---

@app.get("/api/restaurants")
def explore_restaurants(
    city: str | None = Query(default=None),
    cuisine: str | None = Query(default=None),
    q: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    uid = resolve_user_from_token(authorization)
    profile = get_profile(uid) if uid else {"city": city or "Bengaluru", "diet": "nonveg", "allergens": []}
    target_city = city or profile["city"]

    out = []
    q_low = (q or "").strip().lower()
    for r in RESTAURANTS:
        if target_city and r["city"].lower() != target_city.lower():
            continue
        if cuisine and cuisine.lower() != "all" and cuisine.lower() not in r["cuisine"].lower():
            continue
        dishes = []
        for d in DISHES_BY_REST.get(r["id"], []):
            safe_ok, reason = is_dish_safe(d, profile)
            if q_low and q_low not in (d["name"] + " " + r["name"] + " " + r["cuisine"]).lower():
                continue
            dishes.append(
                {
                    **d,
                    "eta_minutes": compute_eta_minutes(r, d, profile),
                    "safe_for_user": safe_ok,
                    "safety_reason": reason,
                }
            )
        if q_low and not dishes:
            continue
        out.append({"restaurant": sanitize_restaurant(r), "dishes": dishes})
    return {"city": target_city, "restaurants": out}


@app.get("/api/restaurants/{restaurant_id}/menu")
def get_restaurant_menu(restaurant_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    res = get_menu_tool(uid, {"restaurant_id": restaurant_id})
    if "error" in res:
        return JSONResponse(res, status_code=404)
    return JSONResponse(res)


@app.get("/api/cart")
def api_view_cart(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    uid = _require_user(authorization)
    return view_cart_tool(uid)


@app.post("/api/cart/items")
async def api_update_cart_item(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Request body must be a JSON object."}, status_code=400)
    res = add_to_cart_tool(uid, payload)
    if "error" in res:
        return JSONResponse(res, status_code=400)
    return JSONResponse(res)


@app.delete("/api/cart/items/{dish_id}")
def api_delete_cart_item(dish_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    res = add_to_cart_tool(uid, {"dish_id": dish_id, "mode": "remove"})
    if "error" in res:
        return JSONResponse(res, status_code=404)
    return JSONResponse(res)


@app.post("/api/cart/clear")
def api_clear_cart(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    uid = _require_user(authorization)
    return clear_cart(uid)


@app.post("/api/orders/preview")
async def api_preview_order(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    res = preview_order_tool(uid, payload if isinstance(payload, dict) else {})
    if "error" in res:
        status = 409 if res.get("requires_reconfirmation") else 400
        return JSONResponse(res, status_code=status)
    return JSONResponse(res)


@app.post("/api/orders")
async def api_place_order(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    res = place_order_tool(uid, payload if isinstance(payload, dict) else {})
    if "error" in res:
        return JSONResponse(res, status_code=400)
    return JSONResponse(res, status_code=201)


@app.get("/api/orders")
def get_orders(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    uid = _require_user(authorization)
    return {"orders": list_user_orders(uid)}


@app.get("/api/preferences")
def get_preferences(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    uid = _require_user(authorization)
    return get_user_preferences(uid)


# --- G3: Live Order Status SSE Push ---

@app.get("/api/orders/stream")
async def stream_orders(
    token: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> StreamingResponse:
    uid = _require_user(authorization, token)
    queue = subscribe_orders(uid)

    async def event_gen():
        try:
            # Send initial snapshot
            yield f"event: snapshot\ndata: {json.dumps({'orders': list_user_orders(uid)})}\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: order_update\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield "event: ping\ndata: {}\n\n"
        finally:
            unsubscribe_orders(uid, queue)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/api/orders/{order_id}")
def api_track_order(order_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    res = track_order_tool(uid, {"order_id": order_id})
    if "error" in res:
        return JSONResponse(res, status_code=404)
    return JSONResponse(res)


@app.post("/api/orders/{order_id}/cancel")
def api_cancel_order(order_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    res = cancel_order_tool(uid, {"order_id": order_id})
    if "error" in res:
        status = 404 if "not found" in res["error"].lower() else 409
        return JSONResponse(res, status_code=status)
    return JSONResponse(res)


# --- M4 / G1: Genie Streaming Chat Agent ---

@app.post("/api/chat")
async def chat_endpoint(request: Request, authorization: str | None = Header(default=None)):
    uid = _require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)

    message = str(payload.get("message") or "").strip()
    if not message:
        return JSONResponse({"error": "Message cannot be empty."}, status_code=400)

    session_id = str(payload.get("session_id") or "default")[:64]
    override_key = payload.get("llm_api_key")
    stream = bool(payload.get("stream", True))

    if stream:
        return StreamingResponse(
            stream_agent_turn(uid, message, session_id, override_key),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    outcome = await run_agent_turn(uid, message, session_id, override_key)
    return JSONResponse(outcome)


# --- Bonus: Group Ordering via Shared Link ---

@app.post("/api/groups")
async def api_create_group(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    uid = _require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    return create_group_order(uid, str(payload.get("title") or ""))


@app.get("/api/groups/{group_id}")
def api_get_group(group_id: str) -> JSONResponse:
    grp = get_group_order(group_id)
    if not grp:
        return JSONResponse({"error": "Group order not found."}, status_code=404)
    return JSONResponse(grp)


@app.post("/api/groups/{group_id}/items")
async def api_add_group_item(group_id: str, request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    res = add_group_item(
        group_id=group_id,
        participant_name=str(payload.get("participant_name") or "Friend"),
        dish_id=str(payload.get("dish_id") or ""),
        quantity=int(payload.get("quantity") or 1),
        participant_diet=str(payload.get("diet") or "nonveg"),
        participant_allergens=payload.get("allergens") or [],
    )
    if "error" in res:
        return JSONResponse(res, status_code=400)
    return JSONResponse(res)


@app.post("/api/groups/{group_id}/merge")
def api_merge_group(group_id: str, authorization: str | None = Header(default=None)) -> JSONResponse:
    uid = _require_user(authorization)
    res = merge_group_to_cart(group_id, uid)
    if "error" in res:
        return JSONResponse(res, status_code=400)
    return JSONResponse(res)


# --- M3: Streamable HTTP MCP Endpoint (/mcp) ---

@app.post("/mcp")
async def mcp_post(
    request: Request,
    authorization: str | None = Header(default=None),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
):
    uid = resolve_user_from_token(authorization)
    if not uid:
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32001, "message": "Authorization: Bearer <token> required."}},
            status_code=401,
        )
    if not validate_mcp_session(mcp_session_id, uid):
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32003, "message": "Mcp-Session-Id does not belong to authenticated user."}},
            status_code=403,
        )
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error: invalid JSON."}},
            status_code=400,
        )

    if isinstance(payload, list):
        if not payload:
            return JSONResponse(
                {"jsonrpc": "2.0", "error": {"code": -32600, "message": "Invalid Request: empty batch."}},
                status_code=400,
            )
        responses = []
        session_id_out = None
        for item in payload:
            status, body, sid = handle_mcp_jsonrpc(uid, item)
            if sid:
                session_id_out = sid
            if body is not None:
                responses.append(body)
        headers = {"Mcp-Session-Id": session_id_out} if session_id_out else {}
        if not responses:
            return Response(status_code=202, headers=headers)
        return JSONResponse(responses, status_code=200, headers=headers)

    status, body, sid = handle_mcp_jsonrpc(uid, payload)
    headers = {"Mcp-Session-Id": sid} if sid else {}
    if body is None:
        return Response(status_code=status, headers=headers)
    return JSONResponse(body, status_code=status, headers=headers)


@app.get("/mcp")
async def mcp_get(
    authorization: str | None = Header(default=None),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
):
    uid = resolve_user_from_token(authorization)
    if not uid:
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32001, "message": "Authorization: Bearer <token> required."}},
            status_code=401,
        )
    if not validate_mcp_session(mcp_session_id, uid):
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32003, "message": "Mcp-Session-Id does not belong to authenticated user."}},
            status_code=403,
        )

    async def mcp_sse():
        yield "event: endpoint\ndata: /mcp\n\n"
        for _ in range(20):
            await asyncio.sleep(15)
            yield ": keepalive\n\n"

    return StreamingResponse(mcp_sse(), media_type="text/event-stream")


@app.delete("/mcp")
def mcp_delete(
    authorization: str | None = Header(default=None),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
) -> Response:
    uid = resolve_user_from_token(authorization)
    if not uid:
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32001, "message": "Authorization: Bearer <token> required."}},
            status_code=401,
        )
    if not close_mcp_session(mcp_session_id, uid):
        return JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32003, "message": "Mcp-Session-Id does not belong to authenticated user."}},
            status_code=403,
        )
    return Response(status_code=204)


@app.get("/api/mcp/schema")
def mcp_schema_preview() -> dict[str, Any]:
    """Public inspection endpoint for the UI's MCP Inspector tab."""
    return {"endpoint": "/mcp", "protocol": "Streamable HTTP (JSON-RPC 2.0)", "tools": MCP_TOOLS}


# --- Static Web App ---

app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(WEB_DIR / "index.html"))
