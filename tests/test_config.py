"""Tests for configuration management."""

import os
import tempfile
from pathlib import Path

import pytest

from iot_query.config import Settings, _substitute_env_vars, reset_settings


class TestEnvSubstitution:
    """Test environment variable substitution."""
    
    def test_simple_substitution(self, monkeypatch):
        """Simple ${VAR} should be substituted."""
        monkeypatch.setenv("TEST_VAR", "test_value")
        
        result = _substitute_env_vars("prefix_${TEST_VAR}_suffix")
        assert result == "prefix_test_value_suffix"
    
    def test_default_value(self, monkeypatch):
        """${VAR:-default} should use default when VAR is unset."""
        monkeypatch.delenv("UNSET_VAR", raising=False)
        
        result = _substitute_env_vars("${UNSET_VAR:-default_value}")
        assert result == "default_value"
    
    def test_default_value_not_used(self, monkeypatch):
        """${VAR:-default} should use VAR when set."""
        monkeypatch.setenv("SET_VAR", "actual_value")
        
        result = _substitute_env_vars("${SET_VAR:-default_value}")
        assert result == "actual_value"
    
    def test_nested_dict(self, monkeypatch):
        """Substitution should work in nested dicts."""
        monkeypatch.setenv("DB_HOST", "localhost")
        monkeypatch.setenv("DB_PORT", "5432")
        
        config = {
            "database": {
                "host": "${DB_HOST}",
                "port": "${DB_PORT}"
            }
        }
        
        result = _substitute_env_vars(config)
        assert result["database"]["host"] == "localhost"
        assert result["database"]["port"] == "5432"
    
    def test_list_substitution(self, monkeypatch):
        """Substitution should work in lists."""
        monkeypatch.setenv("SCHEMA1", "iot")
        monkeypatch.setenv("SCHEMA2", "analytics")
        
        config = ["${SCHEMA1}", "${SCHEMA2}"]
        
        result = _substitute_env_vars(config)
        assert result == ["iot", "analytics"]


class TestSettings:
    """Test Settings loading."""
    
    def test_default_settings(self):
        """Default settings should be valid."""
        reset_settings()
        settings = Settings()
        
        assert settings.mcp.transport == "stdio"
        assert settings.database.dialect == "postgresql"
        assert settings.database.port == 5432
        assert settings.guardrails.require_limit is True
    
    def test_yaml_loading(self, monkeypatch):
        """Settings should load from YAML file."""
        monkeypatch.setenv("PG_PASSWORD", "secret")
        
        yaml_content = """
mcp:
  transport: stdio
  log_level: DEBUG

database:
  host: testhost
  port: 5433
  database: testdb
  user: testuser
  password: ${PG_PASSWORD}
  schemas_allowlist:
    - test_schema

guardrails:
  max_joins: 4
  require_limit: true
"""
        
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write(yaml_content)
            f.flush()
            
            try:
                settings = Settings.from_yaml(f.name)
                
                assert settings.mcp.log_level == "DEBUG"
                assert settings.database.host == "testhost"
                assert settings.database.port == 5433
                assert settings.database.password == "secret"
                assert settings.database.schemas_allowlist == ["test_schema"]
                assert settings.guardrails.max_joins == 4
            finally:
                os.unlink(f.name)
    
    def test_missing_file(self):
        """Should raise error for missing config file."""
        with pytest.raises(FileNotFoundError):
            Settings.from_yaml("/nonexistent/path.yaml")

