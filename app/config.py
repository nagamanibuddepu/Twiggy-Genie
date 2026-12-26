"""Configuration, paths, city coordinates, and contextual metadata."""
from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

DATA_DIR = ROOT_DIR / "1797832421911-twiggy_genie_v1" / "twiggy_genie_v1"
DB_PATH = Path(os.environ.get("TWIGGY_DB_PATH", str(ROOT_DIR / "twiggy.sqlite3")))
WEB_DIR = ROOT_DIR / "web"

PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "0.0.0.0")

# LLM settings (optional — Genie falls back to built-in multi-turn NLU if unset)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
LLM_MODEL = os.environ.get("LLM_MODEL", "").strip()

CONFIRMATION_TTL_SECONDS = 300
HIGH_VALUE_THRESHOLD_INR = 2000
TOKEN_TTL_SECONDS = int(os.environ.get("TWIGGY_TOKEN_TTL_SECONDS", str(7 * 24 * 3600)))
EVAL_TOKEN_TTL_SECONDS = int(os.environ.get("TWIGGY_EVAL_TOKEN_TTL_SECONDS", str(24 * 3600)))
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]

# Order lifecycle simulation timings (seconds since order creation)
STAGE_THRESHOLDS = [
    (0, "PLACED"),
    (8, "ACCEPTED"),
    (18, "PREPARING"),
    (30, "OUT_FOR_DELIVERY"),
    (45, "DELIVERED"),
]

VALID_DIETS = ("veg", "jain", "eggetarian", "nonveg")
KNOWN_ALLERGENS = ("peanut", "dairy", "gluten", "soy", "egg", "shellfish", "tree_nut")

CITY_CENTERS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}

CITY_AREAS: dict[str, list[dict[str, object]]] = {
    "Bengaluru": [
        {"label": "Indiranagar, 12th Main", "lat": 12.9784, "lng": 77.6408},
        {"label": "Koramangala 4th Block", "lat": 12.9352, "lng": 77.6245},
        {"label": "MG Road / Central", "lat": 12.9716, "lng": 77.5946},
        {"label": "Whitefield", "lat": 12.9698, "lng": 77.7500},
    ],
    "Mumbai": [
        {"label": "Bandra West", "lat": 19.0596, "lng": 72.8295},
        {"label": "Lower Parel", "lat": 18.9977, "lng": 72.8376},
        {"label": "Andheri West", "lat": 19.1363, "lng": 72.8277},
        {"label": "Fort / Colaba", "lat": 18.9322, "lng": 72.8322},
    ],
    "Delhi": [
        {"label": "Connaught Place", "lat": 28.6315, "lng": 77.2167},
        {"label": "Hauz Khas", "lat": 28.5494, "lng": 77.2001},
        {"label": "Saket", "lat": 28.5245, "lng": 77.2066},
        {"label": "Rajouri Garden", "lat": 28.6418, "lng": 77.1219},
    ],
    "Hyderabad": [
        {"label": "Jubilee Hills", "lat": 17.4326, "lng": 78.4071},
        {"label": "Banjara Hills", "lat": 17.4156, "lng": 78.4347},
        {"label": "Hitech City", "lat": 17.4435, "lng": 78.3772},
        {"label": "Secunderabad", "lat": 17.4399, "lng": 78.4983},
    ],
    "Chennai": [
        {"label": "T. Nagar", "lat": 13.0418, "lng": 80.2341},
        {"label": "Adyar", "lat": 13.0012, "lng": 80.2565},
        {"label": "Anna Nagar", "lat": 13.0850, "lng": 80.2101},
        {"label": "Velachery", "lat": 12.9815, "lng": 80.2180},
    ],
    "Pune": [
        {"label": "Koregaon Park", "lat": 18.5362, "lng": 73.8940},
        {"label": "Kothrud", "lat": 18.5074, "lng": 73.8077},
        {"label": "Viman Nagar", "lat": 18.5679, "lng": 73.9143},
        {"label": "Shivajinagar", "lat": 18.5308, "lng": 73.8475},
    ],
}

CITY_WEATHER: dict[str, dict[str, object]] = {
    "Bengaluru": {"temp_c": 22, "condition": "Light Breeze & Drizzle", "icon": "🌦️", "vibe": "cozy"},
    "Mumbai": {"temp_c": 29, "condition": "Coastal Warmth", "icon": "🌤️", "vibe": "fresh"},
    "Delhi": {"temp_c": 17, "condition": "Crisp Winter Evening", "icon": "🌫️", "vibe": "warm_comfort"},
    "Hyderabad": {"temp_c": 25, "condition": "Pleasant Clear Sky", "icon": "✨", "vibe": "spiced"},
    "Chennai": {"temp_c": 28, "condition": "Sea Breeze", "icon": "🌊", "vibe": "coastal"},
    "Pune": {"temp_c": 23, "condition": "Cool Hill Breeze", "icon": "🍃", "vibe": "comfort"},
}


def get_time_and_weather_context(city: str = "Bengaluru") -> dict[str, object]:
    """Return IST time-of-day meal slot, weather profile, and smart suggestion prompts."""
    ist = timezone(timedelta(hours=5, minutes=30))
    hour = datetime.now(ist).hour
    if 6 <= hour < 11:
        slot = "Morning Tiffin"
        greeting = "Good morning"
        meal_hint = "light idli, upma, or aloo paratha"
        chips = [
            {"label": "Light breakfast under ₹300", "prompt": "Something light for breakfast under ₹300"},
            {"label": "Crispy Masala Dosa", "prompt": "Order crispy masala dosa"},
        ]
    elif 11 <= hour < 16:
        slot = "Lunch Hour"
        greeting = "Good afternoon"
        meal_hint = "quick bowls, biryani, or thalis under 35 min"
        chips = [
            {"label": "Quick lunch in 30 min", "prompt": "Something that arrives in 30 minutes under ₹350"},
            {"label": "Jain-friendly lunch", "prompt": "Get me a light jain lunch"},
        ]
    elif 16 <= hour < 19:
        slot = "Chai & Cravings"
        greeting = "Evening cravings?"
        meal_hint = "street food, chaat, or crispy snacks"
        chips = [
            {"label": "Evening street food", "prompt": "Order street food or chaat under ₹250"},
            {"label": "Something sweet", "prompt": "A dessert under ₹150"},
        ]
    elif 19 <= hour < 23:
        slot = "Dinner Table"
        greeting = "Good evening"
        meal_hint = "warm curries, biryani, or comfort meals"
        chips = [
            {"label": "Spicy dinner under ₹300", "prompt": "Order something spicy under ₹300 that arrives in 30 minutes"},
            {"label": "Comfort dinner", "prompt": "Comfort food dinner under ₹400"},
        ]
    else:
        slot = "Late-Night Cravings"
        greeting = "Late-night cravings?"
        meal_hint = "fast-prep comfort bowls and desserts"
        chips = [
            {"label": "Fast late-night bite", "prompt": "Something quick under ₹300 that arrives in 30 minutes"},
            {"label": "Midnight dessert", "prompt": "A dessert under ₹200"},
        ]

    weather = CITY_WEATHER.get(city, CITY_WEATHER["Bengaluru"])
    vibe = weather["vibe"]
    if vibe in ("cozy", "warm_comfort"):
        weather_suggestion = f"{weather['icon']} {weather['temp_c']}°C in {city} ({weather['condition']}) — warm & spiced dishes fit right in."
    else:
        weather_suggestion = f"{weather['icon']} {weather['temp_c']}°C in {city} ({weather['condition']}) — fresh {meal_hint}!"

    return {
        "city": city,
        "meal_slot": slot,
        "greeting": greeting,
        "weather": weather,
        "weather_suggestion": weather_suggestion,
        "contextual_chips": chips,
    }
