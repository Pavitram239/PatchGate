"""Application configuration for PatchGate loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


_BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Typed runtime settings for PatchGate's GPU-free 3-stage pipeline."""

    model_config = SettingsConfigDict(
        env_file=(_BACKEND_DIR / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "PatchGate"
    app_version: str = "0.1.0"
    debug: bool = False

    # Hosted LLM API settings (no local GPU inference)
    llm_provider: Literal["openai", "anthropic", "openai_compatible"] = "openai"
    llm_api_key: str = Field(default="", description="API key for the hosted LLM provider.")
    llm_base_url: str = Field(
        default="",
        description="Optional OpenAI-compatible base URL (e.g., OpenRouter, Together, Groq).",
    )
    generator_model: str = "gpt-4o-mini"
    verifier_model: str = "gpt-4o-mini"

    # Stage 1: SWE-Explore-inspired localization budget
    top_k_regions: int = Field(default=5, ge=1, le=20)
    line_budget: int = Field(default=500, ge=50, le=5000)

    # Stage 2: Multi-patch generation & deduplication
    num_candidates: int = Field(default=4, ge=1, le=8)
    jaccard_dedup_threshold: float = Field(default=0.80, ge=0.0, le=1.0)

    # Stage 3: SWE-VERIFIER-inspired rubric gating & selective sandbox
    top_exec_patches: int = Field(default=2, ge=1, le=4)
    rubric_gate_threshold: float = Field(default=0.50, ge=0.0, le=1.0)

    # CPU-only Docker sandbox configuration
    sandbox_image: str = "python:3.12-slim"
    sandbox_timeout_sec: int = Field(default=120, ge=10, le=900)
    sandbox_mem_limit: str = "1g"
    sandbox_cpu_quota: int = Field(default=100_000, ge=10_000)
    workspaces_dir: Path = Path(".patchgate_workspaces")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
