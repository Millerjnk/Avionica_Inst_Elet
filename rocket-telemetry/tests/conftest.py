"""Fixtures e utilidades compartilhadas pelos testes."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from app import create_app
from config import Settings
from telemetry.parser import parse_mapping


def valid_payload(packet_id: int = 1, timestamp_ms: int = 1000, **overrides):
    """Pacote mínimo completo (todos os campos obrigatórios e opcionais)."""

    payload = {
        "packet_id": packet_id,
        "timestamp_ms": timestamp_ms,
        "pressure_hpa": 1000.0,
        "temperature_c": 22.0,
        "altitude_baro_m": 100.0,
        "altitude_fused_m": 100.5,
        "accel_x_g": 1.0,
        "accel_y_g": 0.0,
        "accel_z_g": 0.0,
        "gyro_x_dps": 0.0,
        "gyro_y_dps": 0.0,
        "gyro_z_dps": 0.0,
        "quaternion": {"w": 1.0, "x": 0.0, "y": 0.0, "z": 0.0},
        "rssi_dbm": -70.0,
        "snr_db": 9.0,
    }
    payload.update(overrides)
    return payload


def make_packet(packet_id: int = 1, timestamp_ms: int = 1000, **overrides):
    return parse_mapping(valid_payload(packet_id, timestamp_ms, **overrides))


@pytest.fixture
def events() -> list[tuple[str, dict]]:
    return []


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        recorder_flush_interval_s=0.0,
        sim_rate_hz=100.0,
        sim_duration_s=1.0,
        sim_apogee_m=100.0,
        sim_noise=0.0,
        sim_seed=7,
    )


@pytest.fixture
def app_bundle(settings: Settings):
    logger = logging.getLogger("rocket")
    previous_handlers = list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)
        handler.close()

    app, socketio, processor = create_app(settings, testing=True)
    try:
        yield app, socketio, processor
    finally:
        processor.shutdown()
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in previous_handlers:
            logger.addHandler(handler)
