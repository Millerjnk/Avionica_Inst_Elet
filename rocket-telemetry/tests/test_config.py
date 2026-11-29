"""Configuração por variáveis de ambiente e inicialização sem hardware."""

from __future__ import annotations

from app import create_app
from config import Settings


def test_environment_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("ROCKET_HOST", "0.0.0.0")
    monkeypatch.setenv("ROCKET_PORT", "8123")
    monkeypatch.setenv("ROCKET_DATA_DIR", str(tmp_path / "dados"))
    monkeypatch.setenv("ROCKET_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("ROCKET_SERIAL_PORT", "COM42")
    monkeypatch.setenv("ROCKET_SIM_RATE_HZ", "25")
    monkeypatch.setenv("ROCKET_SIM_SEED", "99")

    settings = Settings.from_env()
    assert settings.host == "0.0.0.0"
    assert settings.port == 8123
    assert settings.data_dir == tmp_path / "dados"
    assert settings.serial_port == "COM42"
    assert settings.sim_rate_hz == 25.0
    assert settings.sim_seed == 99
    assert "http://127.0.0.1:8123" in settings.allowed_origins
    assert "http://localhost:8123" in settings.allowed_origins


def test_public_dict_has_no_secret(monkeypatch):
    monkeypatch.setenv("ROCKET_SECRET_KEY", "super-secret")
    config = Settings.from_env().public_dict()
    assert "secret" not in str(config).lower()
    assert config["render_hz"] == 10


def test_application_starts_without_serial_hardware(monkeypatch, tmp_path):
    monkeypatch.setenv("ROCKET_DATA_DIR", str(tmp_path / "dados"))
    monkeypatch.setenv("ROCKET_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("ROCKET_SERIAL_PORT", "COM_NAO_EXISTE")

    app, _socketio, processor = create_app(testing=True)
    try:
        client = app.test_client()
        assert client.get("/").status_code == 200
        assert client.get("/api/health").get_json()["status"] == "ok"
        assert client.get("/api/serial/ports").status_code == 200
    finally:
        processor.shutdown()
