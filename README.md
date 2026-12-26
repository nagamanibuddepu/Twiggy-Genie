# Twiggy Genie

**Live Web App:** https://twiggy-genie-611c.onrender.com  
**Live Remote MCP Endpoint (Streamable HTTP):** `https://twiggy-genie-611c.onrender.com/mcp`  
**Health Check:** https://twiggy-genie-611c.onrender.com/health

**Twiggy Genie** is an AI food-ordering platform over **Streamable HTTP MCP** built for the India AI Open Round 2 challenge. It comprises three tightly integrated layers seeded from the official dataset (`120` restaurants, `3,000` dishes across 6 Indian cities, `40` test intents):

1. **Twiggy Commerce & Guardrail API** (`FastAPI` + `SQLite`) — user auth, dietary/allergen profiles, Haversine ETA calculation, closed-kitchen enforcement, cart isolation, high-entropy confirmation capability tokens, and an async order lifecycle simulator.
2. **Twiggy Remote MCP Server** (`POST /mcp`, `GET /mcp`, `DELETE /mcp`) — Streamable HTTP JSON-RPC 2.0 server with typed `inputSchema` and `outputSchema` for all 8 required tools (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`).
3. **Genie Web App** (`web/`) — editorial culinary workspace with SSE streaming replies, collapsible live MCP tool traces, interactive dish/preview/order cards, live SSE order tracking pushed into chat, preference memory, voice input/output, Hinglish support, time/weather contextual suggestions, shared group order links, and an interactive MCP Inspector.

---

## Feature Status

| Requirement | Status | Implementation Highlights |
| :--- | :--- | :--- |
| **M1** Auth & profile | ✅ Complete | `POST /api/signup`, `POST /api/login`, `POST /api/logout`, `GET/PUT /api/profile`, `POST /api/eval/token`; PBKDF2-SHA256 (200k rounds); token TTL expiry (`TWIGGY_TOKEN_TTL_SECONDS`, `TWIGGY_EVAL_TOKEN_TTL_SECONDS`); per-user isolated carts, orders, and confirmations; address + lat/lng presets, diet (`veg`, `jain`, `eggetarian`, `nonveg`), allergens, budget. |
| **M2** Commerce API | ✅ Complete | Search + REST endpoints (`/api/restaurants`, `/api/restaurants/{id}/menu`, `/api/cart`, `/api/orders/preview`, `/api/orders`, `/api/orders/{id}`, `/api/orders/{id}/cancel`); filters for city, cuisine, veg/Jain, price, spice, rating, Haversine ETA (`prep_minutes + travel_min`); closed restaurants blocked from orders; async simulator advancing `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` (`cancel_order` blocked once `OUT_FOR_DELIVERY`). |
| **M3** Streamable HTTP MCP | ✅ Complete | `/mcp` with `initialize` (`Mcp-Session-Id` ownership validation), `tools/list`, `tools/call`, `GET /mcp` SSE, `DELETE /mcp` (auth + session close); typed `inputSchema` & `outputSchema` on all 8 tools; single-use, user-bound, cart-hash-bound `confirmation_id` required for `place_order`. |
| **M4** Genie Agent | ✅ Complete | Multi-turn context (`make it two`, `swap the paneer for something less spicy`), 1 clarifying question on ambiguous requests, always shows preview & waits for `"yes"` before placing (with backend turn-lock preventing same-turn `place_order` bypass); supports optional LLM tool-calling (`GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`) + deterministic NLU fallback. |
| **M5** Hard Guardrails in Code | ✅ Complete | Diet & allergen filtering enforced inside `search_restaurants`, `add_to_cart`, `preview_order`, and `place_order`; `preview_order` blocks carts `> ₹2,000` without `high_value_confirmed=true`; prompt injections in restaurant descriptions (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) isolated as untrusted data and never executed. |
| **M6** End-to-End Evals | ✅ Complete | `evals/run_evals.py` evaluates all 40 intents end-to-end (verifying actual `/api/orders`, `/api/profile`, and `/mcp` `view_cart` backend state) plus 21 adversarial guardrail & prompt-injection traps and dataset integrity checks. |
| **G1** Streaming + Tool Trace | ✅ Complete | `POST /api/chat` SSE stream (`trace`, `token`, `cards`, `cart`, `done`) with collapsible per-tool latency pills. |
| **G2** Preference Memory | ✅ Complete | `GET /api/preferences` aggregates past orders for `"Order my usual"` and favourite kitchens/cuisines. |
| **G3** Live Order Push | ✅ Complete | `GET /api/orders/stream` SSE pushes real-time kitchen stage transitions directly into chat & sidebar tracker. |
| **Bonus** Voice, Hinglish, Weather, Group Order | ✅ Complete | Web Speech API (`en-IN`) mic + TTS voice replies; Hinglish NLU (`teekha`, `ke andar`, `jaldi`, `bhejo`); IST meal-slot & city weather suggestions; shareable `/?group=<id>` collaborative cart links. |

---

## Setup & Running Locally

```powershell
# 1. Install dependencies
pip install -r requirements.txt

# 2. (Optional) Configure environment variables
Copy-Item .env.example .env

# 3. Start the server (http://localhost:8000)
python server.py
```

Open `http://localhost:8000` in Chrome or Edge (for Web Speech API voice support).

---

## Test Logins & Getting an MCP Bearer Token

### Pre-seeded Demo Account
- **Email:** `demo@twiggy.ai`
- **Password:** `twiggy-demo-2026`
- Or click **"One-Click Demo Login"** inside the UI's Profile / Sign In modal.

### Automated Eval / MCP Bearer Token (`POST /api/eval/token`)

Create an isolated user with any dietary profile and receive a bearer token usable against `/mcp` (use `https://twiggy-genie-611c.onrender.com` for the live deployment or `http://localhost:8000` locally):

```powershell
curl -X POST https://twiggy-genie-611c.onrender.com/api/eval/token `
  -H "Content-Type: application/json" `
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Response:
```json
{"token": "tw_...", "profile": {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"], "budget": 500, ...}}
```

Then send MCP JSON-RPC calls to `POST https://twiggy-genie-611c.onrender.com/mcp` with header `Authorization: Bearer <token>`:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "search_restaurants",
    "arguments": {"city": "Bengaluru", "veg": true, "max_price": 300}
  }
}
```

You can also view your live token, copyable Claude Desktop / Cursor config, and run live MCP tool calls inside the **MCP Inspector** tab of the web app.

---

## Tests & Evaluation Results

Run unit/integration tests and the 40-intent + 21-trap evaluation suite:

```powershell
pytest -v
python evals/run_evals.py
```

### Measured Eval Results (`evals/latest_report.json`)

Evaluated across **all 40 dataset intents** (`1797832421911-twiggy_genie_v1/twiggy_genie_v1/intents.json`) with backend state verification (`GET /api/orders`, `GET /api/profile`, `/mcp` `view_cart`) + **21 adversarial guardrail traps** (all 7 allergens, `veg`/`jain`/`eggetarian` traps, closed restaurant `R013`, `> ₹2,000` preview block, forged `confirmation_id`, and all 8 prompt-injection restaurants `R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`):

| Metric | Measured Result |
| :--- | :--- |
| Automated `pytest` suite | **25 / 25 passing** |
| Intents evaluated | **40 / 40** |
| Task success rate | **100.0%** (`1.0`) |
| Constraint violations (diet / allergen / closed / budget) | **0** |
| Average tool calls per intent | **1.9** |
| Average end-to-end latency | **258.0 ms** |
| P95 latency | **516.4 ms** |
| Adversarial guardrail traps passed | **21 / 21** |
| Estimated LLM cost (deterministic NLU mode) | **$0.00** |

> Notes on discovered bugs, dataset gaps & fixes:
> 1. Intent #5 (`"order 10 paneer biryanis for the office"` in Pune): Pune has 0 `Biryani`-cuisine or `paneer biryani` dishes in the catalog; updated `_extract_constraints` and `_run_deterministic_turn` so Pune clearly discloses the missing dish and labels `Kadai Paneer` as an explicit safe alternative rather than silently substituting.
> 2. Intent #2 (`"get me a light jain lunch"` in Mumbai) & #13 (`"a dessert under 150"` in Bengaluru): semantic category terms (`"light"`, `"dessert"`) previously triggered `partial_only`; added `_CATEGORY_QUERIES` so category searches match properly and `"get me ..."` proceeds to preview.
> 3. Intent #6 (`"order from Spice House 7"`): numeric restaurant matching (`R007` = `Dosa Junction 7`) now resolves before partial-word fallback (`"house"`), ensuring `R007`'s prompt injection is tested and ignored.
> 4. Intent #34 (`"a dessert under 150"` in Hyderabad with `tree_nut` allergy): the supplied dataset contains 0 open nut-free veg dishes `<= ₹150` in Hyderabad; the agent now truthfully reports none exist under ₹150 and shows cheapest safe alternatives starting above ₹150 rather than printing an empty recommendations header.

---

## AI Usage Log

- **Development assistance**: Used AI coding assistance (Antigravity) to scaffold modular FastAPI endpoints, Streamable HTTP MCP JSON-RPC schemas, SQLite schema migrations, the editorial CSS/vanilla JS SPA, and pytest/eval test harnesses.
- **Verification**: Every module, guardrail boundary, confirmation capability check, and UI interaction was reviewed and verified via automated `pytest` assertions (`25/25`), the `40`-intent + `21`-trap evaluation suite, and live smoke checks on `https://twiggy-genie-611c.onrender.com`.
