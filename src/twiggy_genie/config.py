"""Application settings.

Values come from the environment (.env.local for local dev, real env vars
in production) — never hardcode secrets in code. Missing DATABASE_URL is a
fail-fast error, not a silent surprise later (Lecture 06 setup pattern).
"""

import os
from functools import lru_cache

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class Settings(BaseModel):
    database_url: str = Field(min_length=1)
    openrouter_api_key: str | None = None
    openrouter_model: str = "openai/gpt-4o-mini"
    # Step 9 LLM providers (user-locked): Gemini primary, Groq fallback.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"


@lru_cache
def get_settings() -> Settings:
    # Existing environment wins over files; .env.local is the local-dev file.
    load_dotenv(".env.local")
    load_dotenv()

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError(
            "DATABASE_URL is not set. Copy .env.example to .env.local "
            "and fill it in, then restart the process."
        )

    return Settings(
        database_url=database_url,
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY") or None,
        openrouter_model=os.getenv("OPENROUTER_MODEL") or "openai/gpt-4o-mini",
        gemini_api_key=os.getenv("GEMINI_API_KEY") or None,
        gemini_model=os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite",
        groq_api_key=os.getenv("GROQ_API_KEY") or None,
        groq_model=os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b",
    )
