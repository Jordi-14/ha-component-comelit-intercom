"""Shared fixtures for the supported Home Assistant runtime."""

import pytest


@pytest.fixture
def sample_apt_address() -> str:
    return "00000001"


@pytest.fixture
def sample_token() -> str:
    return "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"


@pytest.fixture(autouse=True)
def managed_instance_id(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "custom_components.comelit_intercom.config_flow.async_get_instance_id",
        AsyncMock(return_value="12345678abcdef00"),
    )
