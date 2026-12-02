"""Hosted LLM API client wrapper for PatchGate (100% GPU-free)."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from openai import AsyncOpenAI, BadRequestError, RateLimitError

from app.config import Settings

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


class LLMConfigurationError(RuntimeError):
    """Raised when no valid hosted LLM API key is configured."""


class HostedLLMClient:
    """Unified async client for OpenAI, OpenAI-compatible (Groq/Gemini/OpenRouter), and Anthropic."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._openai_client: AsyncOpenAI | None = None
        self._anthropic_client: Any = None

    @property
    def is_configured(self) -> bool:
        """Return True if a non-placeholder API key is present."""
        key = (self.settings.llm_api_key or "").strip()
        return bool(key) and not key.startswith("your-")

    def _get_openai_client(self) -> AsyncOpenAI:
        if self._openai_client is None:
            kwargs: dict[str, Any] = {"api_key": self.settings.llm_api_key, "timeout": 45.0}
            if self.settings.llm_base_url:
                kwargs["base_url"] = self.settings.llm_base_url.rstrip("/")
            self._openai_client = AsyncOpenAI(**kwargs)
        return self._openai_client

    def _get_anthropic_client(self) -> Any:
        if self._anthropic_client is None:
            from anthropic import AsyncAnthropic

            self._anthropic_client = AsyncAnthropic(api_key=self.settings.llm_api_key, timeout=45.0)
        return self._anthropic_client

    async def complete(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 2048,
        max_retries: int = 3,
        disable_reasoning: bool = False,
    ) -> str:
        """Send a chat completion request to the configured hosted LLM API with rate-limit backoff."""
        if not self.is_configured:
            raise LLMConfigurationError(
                "Hosted LLM API key is missing. Set LLM_API_KEY in backend/.env."
            )

        target_model = model or self.settings.generator_model
        for attempt in range(max_retries):
            try:
                if self.settings.llm_provider == "anthropic":
                    return await self._complete_anthropic(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        model=target_model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                return await self._complete_openai(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    model=target_model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    disable_reasoning=disable_reasoning,
                )
            except RateLimitError:
                if attempt == max_retries - 1:
                    raise
                await asyncio.sleep(2.0 * (attempt + 1))
        return ""

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 2048,
    ) -> dict[str, Any]:
        """Request a completion and parse a JSON object from raw or fenced output."""
        is_openrouter = "openrouter.ai" in (self.settings.llm_base_url or "").lower()
        raw = await self.complete(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            disable_reasoning=is_openrouter,
        )
        return extract_json_object(raw)

    async def _complete_openai(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float,
        max_tokens: int,
        disable_reasoning: bool = False,
    ) -> str:
        client = self._get_openai_client()
        kwargs: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if disable_reasoning:
            kwargs["extra_body"] = {"reasoning": {"enabled": False}}
        try:
            response = await client.chat.completions.create(**kwargs)
        except BadRequestError:
            if not disable_reasoning:
                raise
            kwargs.pop("extra_body", None)
            response = await client.chat.completions.create(**kwargs)
        return (response.choices[0].message.content or "").strip()

    async def _complete_anthropic(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        client = self._get_anthropic_client()
        response = await client.messages.create(
            model=model,
            system=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            messages=[{"role": "user", "content": user_prompt}],
        )
        parts = [block.text for block in response.content if getattr(block, "type", None) == "text"]
        return "\n".join(parts).strip()


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract and parse the first JSON object from an LLM response."""
    cleaned = text.strip()
    match = _JSON_BLOCK_RE.search(cleaned)
    if match:
        cleaned = match.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(cleaned[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Could not parse JSON object from LLM output: {text[:200]!r}")
