"""Env-driven config, validated at import."""
import os

from dotenv import load_dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT, ".env"))

# --- data ---------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError(
        "DATABASE_URL is not set. Expected it in the environment, or in a .env file "
        "in the project root."
    )

# The vendor this service serves.
VENDOR_ID = os.getenv("SPREEBLICK_VENDOR_ID", "00000000-0000-0000-0000-000000000001")

SCHEMA = "spreeblick"

# --- Bedrock ------------------------------------------------------------
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY")

MODEL_READER = os.getenv("BEDROCK_MODEL_READER", "qwen.qwen3-32b-v1:0")
MODEL_GROUNDER = os.getenv("BEDROCK_MODEL_GROUNDER", "zai.glm-5")
MODEL_PLANNER = os.getenv("BEDROCK_MODEL_PLANNER", "qwen.qwen3-32b-v1:0")
MODEL_REVIEWER = os.getenv("BEDROCK_MODEL_REVIEWER", "zai.glm-5")

MODEL_FOR_ROLE = {
    "reader": MODEL_READER,
    "grounder": MODEL_GROUNDER,
    "planner": MODEL_PLANNER,
    "reviewer": MODEL_REVIEWER,
}

# Models that reject the temperature field.
NO_TEMPERATURE_MODELS = ("moonshotai.kimi",)
ROLES_WITHOUT_TEMPERATURE = {
    role for role, mid in MODEL_FOR_ROLE.items()
    if any(m in mid for m in NO_TEMPERATURE_MODELS)
}

# 2026 has bookings; 2027 is planned.
YEARS = (2026, 2027)
MONTHS = (6, 7, 8)

# --- bounds -------------------------------------------------------------
def _non_negative_int(name: str, default: str) -> int:
    value = int(os.getenv(name, default))
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


VERIFIER_MAX_RETRIES = _non_negative_int("SPREEBLICK_VERIFIER_MAX_RETRIES", "2")
CONTENT_SUFFICIENCY_MAX_RETRIES = _non_negative_int("SPREEBLICK_SUFFICIENCY_MAX_RETRIES", "1")
MAX_RETRIES_PER_PLAN = _non_negative_int("SPREEBLICK_MAX_RETRIES_PER_PLAN", "8")
MAX_REVIEW_ROUNDS = _non_negative_int("SPREEBLICK_MAX_REVIEW_ROUNDS", "1")
PLAN_RUN_STALE_MINUTES = _non_negative_int("SPREEBLICK_PLAN_RUN_STALE_MINUTES", "10")

# Plan runs allowed per 24 hours; 0 stops generation.
MAX_PLAN_RUNS_PER_DAY = _non_negative_int("SPREEBLICK_MAX_PLAN_RUNS_PER_DAY", "20")

# Grounded share below which a run is marked degraded.
MIN_GROUNDED_SHARE = float(os.getenv("SPREEBLICK_MIN_GROUNDED_SHARE", "0.75"))

# --- CORS ---------------------------------------------------------------
# Unset allows no browser origin.
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
