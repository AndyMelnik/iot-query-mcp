"""Configuration management for IoT Query MCP Server.

Supports YAML config with environment variable substitution.
"""

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings


def _substitute_env_vars(value: Any) -> Any:
    """Recursively substitute ${VAR} and ${VAR:-default} patterns."""
    if isinstance(value, str):
        pattern = r'\$\{([^}:]+)(?::-([^}]*))?\}'
        
        def replacer(match: re.Match) -> str:
            var_name = match.group(1)
            default = match.group(2) if match.group(2) is not None else ""
            return os.environ.get(var_name, default)
        
        return re.sub(pattern, replacer, value)
    elif isinstance(value, dict):
        return {k: _substitute_env_vars(v) for k, v in value.items()}
    elif isinstance(value, list):
        return [_substitute_env_vars(item) for item in value]
    return value


class MCPTransportSSE(BaseModel):
    """SSE transport configuration."""
    host: str = "0.0.0.0"
    port: int = 8000


class MCPConfig(BaseModel):
    """MCP server configuration."""
    transport: str = "stdio"
    sse: MCPTransportSSE = Field(default_factory=MCPTransportSSE)
    log_level: str = "INFO"


class DatabaseConfig(BaseModel):
    """Database configuration."""
    dialect: str = "postgresql"
    host: str = "localhost"
    port: int = 5432
    database: str = "iot_db"
    user: str = "readonly_user"
    password: str = ""
    sslmode: str = "require"
    
    min_pool_size: int = 2
    max_pool_size: int = 10
    
    schemas_allowlist: list[str] = Field(default_factory=lambda: ["raw_business_data", "raw_telematics_data"])
    
    statement_timeout_ms: int = 30000
    default_limit: int = 500
    max_limit: int = 5000


class GuardrailsConfig(BaseModel):
    """SQL guardrails/firewall configuration."""
    deny_keywords: list[str] = Field(default_factory=lambda: [
        "insert", "update", "delete", "drop", "alter", "create",
        "grant", "revoke", "truncate", "copy", "vacuum", "analyze",
        "pg_sleep", "dblink", "lo_import", "lo_export", "listen",
        "notify", "set", "reset", "do", "call"
    ])
    
    max_joins: int = 10
    max_cte: int = 8
    max_subqueries: int = 10
    max_depth: int = 15
    
    require_limit: bool = True
    block_select_star: bool = False
    require_schema_qualifier: bool = False
    block_system_catalogs: bool = True
    
    allowed_system_views: list[str] = Field(default_factory=lambda: [
        "information_schema.tables",
        "information_schema.columns",
        "information_schema.table_constraints",
        "information_schema.key_column_usage",
        "information_schema.referential_constraints",
        "pg_catalog.pg_description",
        "pg_catalog.pg_class",
        "pg_catalog.pg_namespace",
        "pg_catalog.pg_attribute",
        "pg_catalog.pg_stats"
    ])


class ModelConfig(BaseModel):
    """LLM model configuration."""
    provider: str = "openai"
    name: str = "gpt-4o-mini"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    temperature: float = 0.0
    max_tokens: int = 2048
    max_fix_attempts: int = 3


class ModelsConfig(BaseModel):
    """All models configuration."""
    nl_to_sql: ModelConfig = Field(default_factory=ModelConfig)
    interpreter: ModelConfig = Field(default_factory=lambda: ModelConfig(
        temperature=0.3, max_tokens=1024
    ))


class ObservabilityConfig(BaseModel):
    """Observability configuration."""
    log_sql: bool = False
    log_redaction: bool = True
    metrics: bool = True
    request_id_header: str = "X-Request-ID"


class CacheConfig(BaseModel):
    """Caching configuration."""
    schema_ttl_seconds: int = 600
    table_description_ttl_seconds: int = 300
    max_size: int = 1000


class Settings(BaseSettings):
    """Main settings container."""
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    
    @classmethod
    def from_yaml(cls, path: str | Path) -> "Settings":
        """Load settings from YAML file with env substitution."""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {path}")
        
        with open(path) as f:
            raw_config = yaml.safe_load(f)
        
        config = _substitute_env_vars(raw_config)
        return cls(**config)
    
    @classmethod
    def load(cls, config_path: str | Path | None = None) -> "Settings":
        """Load settings from default locations or specified path."""
        if config_path:
            return cls.from_yaml(config_path)
        
        # Try default locations
        search_paths = [
            Path("config/config.yaml"),
            Path("config.yaml"),
            Path.home() / ".config" / "iot-query" / "config.yaml",
        ]
        
        for path in search_paths:
            if path.exists():
                return cls.from_yaml(path)
        
        # Return defaults
        return cls()


# Global settings instance (lazy loaded)
_settings: Settings | None = None


def get_settings(config_path: str | Path | None = None) -> Settings:
    """Get or create global settings instance."""
    global _settings
    if _settings is None:
        _settings = Settings.load(config_path)
    return _settings


def reset_settings() -> None:
    """Reset global settings (for testing)."""
    global _settings
    _settings = None
