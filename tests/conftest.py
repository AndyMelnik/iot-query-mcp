"""Pytest configuration and shared fixtures."""

import pytest
import sys
from pathlib import Path

# Add src to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


@pytest.fixture(autouse=True)
def reset_settings_fixture():
    """Reset settings before each test."""
    from iot_query.config import reset_settings
    reset_settings()
    yield
    reset_settings()

