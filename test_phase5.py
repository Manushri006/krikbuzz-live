"""Phase 5 production configuration and deployment artifact verification tests."""
import os
from pathlib import Path
from unittest.mock import AsyncMock

os.environ.pop("LLM_URL", None)
os.environ.pop("LLM_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.update(
    DB_PATH=":memory:",
    SIM="0",
    ADMIN_EMAIL="admin@k.com",
    ADMIN_PASSWORD="adminpass1",
    SECRET="phase5-test-secret",
)

import pytest

import app as A


ROOT = Path(__file__).parent


def test_production_cors_resolution(monkeypatch):
    monkeypatch.setattr(A, "IS_PROD", True)
    monkeypatch.setattr(A, "CORS_ORIGINS", [])
    assert A._resolve_cors_origins() == []

    monkeypatch.setattr(A, "CORS_ORIGINS", ["https://krikbuzz.example.com"])
    assert A._resolve_cors_origins() == ["https://krikbuzz.example.com"]

    monkeypatch.setattr(A, "IS_PROD", False)
    monkeypatch.setattr(A, "CORS_ORIGINS", [])
    assert A._resolve_cors_origins() == ["*"]


def test_production_config_validation(monkeypatch):
    monkeypatch.setattr(A, "IS_PROD", True)

    monkeypatch.delenv("SECRET", raising=False)
    with pytest.raises(RuntimeError, match="SECRET"):
        A._validate_production_config()

    monkeypatch.setenv("SECRET", "too-short")
    with pytest.raises(RuntimeError, match="SECRET"):
        A._validate_production_config()

    monkeypatch.setenv("SECRET", "a-strong-secret-value-over-16-chars")
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("ADMIN_PASSWORD", "12345")
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        A._validate_production_config()

    monkeypatch.setenv("ADMIN_PASSWORD", "strongpass123")
    A._validate_production_config()  # must pass without raising


def test_deployment_files_hardened():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "redis>=5.0" in dockerfile
    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "--proxy-headers" in dockerfile
    assert "${PORT:-8000}" in dockerfile

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "change-me-shared-secret" not in compose
    assert "adminpass123" not in compose
    assert "${SECRET:?" in compose
    assert "${ADMIN_EMAIL:?" in compose
    assert "${ADMIN_PASSWORD:?" in compose
    assert "condition: service_healthy" in compose
    assert "SIM=1" in compose and "SIM=0" in compose
    assert "redis_data:/data" in compose and "krikbuzz_data:/data" in compose
    assert "ENV=production" in compose

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore and "*.db" in gitignore and "!.env.example" in gitignore

    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".env" in dockerignore and "*.db" in dockerignore and "*.db-wal" in dockerignore and "*.db-shm" in dockerignore

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "SECRET=" in env_example and "CORS_ORIGINS=" in env_example and "REDIS_URL=" in env_example

    render_yaml = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "healthCheckPath: /api/health" in render_yaml
    assert "generateValue: true" in render_yaml
    assert "ENV" in render_yaml and "production" in render_yaml
