"""LLM client abstraction for multiple providers."""

from abc import ABC, abstractmethod
from typing import Any

import httpx
from openai import AsyncOpenAI
import structlog

from ..config import ModelConfig, get_settings

logger = structlog.get_logger(__name__)


class LLMClient(ABC):
    """Abstract base class for LLM clients."""
    
    @abstractmethod
    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        max_tokens: int | None = None
    ) -> str:
        """Generate completion from messages."""
        pass
    
    @abstractmethod
    async def close(self) -> None:
        """Close client resources."""
        pass


class OpenAIClient(LLMClient):
    """OpenAI-compatible API client (works with OpenAI, Azure, local servers)."""
    
    def __init__(self, config: ModelConfig):
        self.config = config
        self.client = AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=60.0
        )
    
    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        max_tokens: int | None = None
    ) -> str:
        """Generate completion using OpenAI API."""
        try:
            response = await self.client.chat.completions.create(
                model=self.config.name,
                messages=messages,  # type: ignore
                temperature=temperature or self.config.temperature,
                max_tokens=max_tokens or self.config.max_tokens
            )
            
            content = response.choices[0].message.content
            return content or ""
            
        except Exception as e:
            logger.error("openai_completion_error", error=str(e))
            raise
    
    async def close(self) -> None:
        """Close the client."""
        await self.client.close()


class ModelScopeClient(LLMClient):
    """ModelScope API client for SQL generation models."""
    
    def __init__(self, config: ModelConfig):
        self.config = config
        self.client = httpx.AsyncClient(
            base_url=config.base_url,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json"
            },
            timeout=60.0
        )
    
    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        max_tokens: int | None = None
    ) -> str:
        """Generate completion using ModelScope API."""
        try:
            response = await self.client.post(
                "/chat/completions",
                json={
                    "model": self.config.name,
                    "messages": messages,
                    "temperature": temperature or self.config.temperature,
                    "max_tokens": max_tokens or self.config.max_tokens
                }
            )
            response.raise_for_status()
            
            data = response.json()
            return data["choices"][0]["message"]["content"]
            
        except Exception as e:
            logger.error("modelscope_completion_error", error=str(e))
            raise
    
    async def close(self) -> None:
        """Close the client."""
        await self.client.aclose()


def create_llm_client(config: ModelConfig) -> LLMClient:
    """Factory function to create appropriate LLM client."""
    provider = config.provider.lower()
    
    if provider in ("openai", "dashscope", "local"):
        return OpenAIClient(config)
    elif provider == "modelscope":
        return ModelScopeClient(config)
    else:
        # Default to OpenAI-compatible
        logger.warning(f"Unknown provider '{provider}', using OpenAI-compatible client")
        return OpenAIClient(config)


# Singleton clients
_nl2sql_client: LLMClient | None = None
_interpreter_client: LLMClient | None = None


async def get_nl2sql_client() -> LLMClient:
    """Get or create NL→SQL LLM client."""
    global _nl2sql_client
    if _nl2sql_client is None:
        config = get_settings().models.nl_to_sql
        _nl2sql_client = create_llm_client(config)
    return _nl2sql_client


async def get_interpreter_client() -> LLMClient:
    """Get or create interpreter LLM client."""
    global _interpreter_client
    if _interpreter_client is None:
        config = get_settings().models.interpreter
        _interpreter_client = create_llm_client(config)
    return _interpreter_client


async def close_clients() -> None:
    """Close all LLM clients."""
    global _nl2sql_client, _interpreter_client
    
    if _nl2sql_client:
        await _nl2sql_client.close()
        _nl2sql_client = None
    
    if _interpreter_client:
        await _interpreter_client.close()
        _interpreter_client = None
