"""Settings loaded from the .env file."""
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USER_IDS = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Africa/Cairo"))
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "20"))

DATA_DIR = BASE_DIR / "data"
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "agent.db"
FILES_DIR.mkdir(parents=True, exist_ok=True)

# Providers are tried in this order. When one hits its limit or fails, the next one is used.
PROVIDERS = []
if os.getenv("GEMINI_API_KEY"):
    PROVIDERS.append({
        "name": "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "api_key": os.getenv("GEMINI_API_KEY"),
        "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        # If the main model is busy (503) or gone (404), these are tried automatically:
        "backup_models": ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-flash-latest",
                          "gemini-3.5-flash-lite", "gemini-flash-lite-latest"],
        "vision": True,
    })
if os.getenv("GROQ_API_KEY"):
    PROVIDERS.append({
        "name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "api_key": os.getenv("GROQ_API_KEY"),
        "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"),
        "backup_models": ["qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
        "vision": False,
        # Groq's free tier allows ~8000 tokens per minute, so each request is trimmed to fit.
        "max_input_tokens": 5200,
    })
if os.getenv("OPENROUTER_API_KEY"):
    PROVIDERS.append({
        "name": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": os.getenv("OPENROUTER_API_KEY"),
        "model": os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free"),
        "vision": False,
    })

# ===== LinkedIn (official API) =====
LINKEDIN_CLIENT_ID = os.getenv("LINKEDIN_CLIENT_ID", "").strip()
LINKEDIN_CLIENT_SECRET = os.getenv("LINKEDIN_CLIENT_SECRET", "").strip()
LINKEDIN_REDIRECT_URI = os.getenv("LINKEDIN_REDIRECT_URI", "http://localhost:8765/callback").strip()
LINKEDIN_VERSION = os.getenv("LINKEDIN_VERSION", "").strip()  # optional, e.g. 202610
