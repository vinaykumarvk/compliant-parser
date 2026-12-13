"""ADR-006 D-P6-5: KIS reads its database only from KIS_DATABASE_URL and refuses to start without it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.config import MissingDatabaseURL, Settings, require_database_url
from src.main import create_app

HOST_DB_ENV = ("DATABASE_URL", "CLOUD_SQL_CONNECTION_NAME", "DB_USER", "DB_NAME", "DB_PASSWORD")


def _host_database_env(monkeypatch) -> None:
    """The bundling IQW app's own database settings are present; only KIS_DATABASE_URL is missing."""
    monkeypatch.delenv("KIS_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://iqw:test-host-db@db/iqw")
    monkeypatch.setenv("CLOUD_SQL_CONNECTION_NAME", "test-project:test-region:test-instance")
    monkeypatch.setenv("DB_USER", "iqw")
    monkeypatch.setenv("DB_NAME", "iqw")
    monkeypatch.setenv("DB_PASSWORD", "test-host-db")


def test_kis_ignores_the_host_database_settings(monkeypatch) -> None:
    _host_database_env(monkeypatch)

    settings = Settings.from_env()

    assert settings.database_url is None
    assert settings.cloud_sql_connection_name is None
    assert settings.db_password is None
    with pytest.raises(MissingDatabaseURL, match="KIS_DATABASE_URL"):
        require_database_url(settings)


def test_kis_refuses_to_start_without_kis_database_url(monkeypatch) -> None:
    _host_database_env(monkeypatch)
    app = create_app(Settings.from_env())

    with pytest.raises(MissingDatabaseURL, match="KIS_DATABASE_URL"):
        with TestClient(app):
            pass


def test_kis_database_url_is_used_when_set(monkeypatch, tmp_path) -> None:
    _host_database_env(monkeypatch)
    url = f"sqlite+aiosqlite:///{tmp_path}/kis.db"
    monkeypatch.setenv("KIS_DATABASE_URL", url)

    settings = Settings.from_env()

    assert require_database_url(settings) == url
