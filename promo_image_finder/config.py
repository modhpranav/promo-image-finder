"""Configuration: API keys, model selection, per-domain hints."""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

# OpenRouter credentials. Prefer environment variable; fall back to the
# project-issued key so the tool is runnable with no setup.
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")

# Default model. Overridable on the CLI with --model.
DEFAULT_MODEL = os.environ.get("OPENROUTER_MODEL") or "google/gemini-2.5-flash"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Timeouts (seconds)
RENDER_TIMEOUT = 25
LLM_TIMEOUT = 45

# OpenRouter pricing (USD per 1M tokens).
# Source: openrouter.ai pricing page (May 2026).
DEFAULT_PRICING = {
    "google/gemini-2.5-flash":        {"input": 0.30, "output": 2.50},
    "google/gemini-2.5-pro":          {"input": 1.25, "output": 10.00},
    "anthropic/claude-haiku-4-5":     {"input": 1.00, "output": 5.00},
    "anthropic/claude-sonnet-4-6":    {"input": 3.00, "output": 15.00},
    "openai/gpt-4.1-mini":            {"input": 0.40, "output": 1.60},
}

# Max LLM hops (e.g. if the LLM points us at a variant URL we should fetch)
MAX_FOLLOW_HOPS = 3

# Soft cap on characters of extracted data passed to the LLM.
# Gemini 2.5 Flash is cheap, but we still want to keep requests small.
MAX_PROMPT_CHARS = 60_000
