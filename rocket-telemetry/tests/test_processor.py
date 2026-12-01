"""Ciclo de vida da sessão, gravação e aquisição serial simulada."""

from __future__ import annotations

import csv
import logging
import threading
import time

import pytest

from config import Settings
from telemetry.processor import SessionError, TelemetryProcessor
from telemetry.simulator import SimulatedSample, SimulatorConfig
from telemetry.state import TelemetryState

from .conftest import valid_payload


class FakeSimulator:
    """Simulador controlado: emite N amostras e termina imediatamente."""

    def __init__(self, config: SimulatorConfig, count: int = 5):
        self.config = config
        self.count = count
        self.index = 0
        self.finished = False

    def step(self, dt=None):
        if self.index >= self.count:
            self.finished = True
            return None
        self.index += 1
        payload = valid_payload(
            packet_id=self.index,
            timestamp_ms=self.index * 50,
            altitude_baro_m=100.0 + self.index,
            altitude_fused_m=100.5 + self.index,
            accel_x_g=1.5,
        )
        return SimulatedSample(payload=payload, flight_phase="POWERED")


class QuietSerial:
    """Porta serial falsa que apenas bloqueia até ser fechada."""

    def __init__(self, chunks=None, timeout=0.002):
        self._chunks = list(chunks or [])
        self._buffer = b""
        self._closed = False
        self._timeout = timeout
        self._lock = threading.Lock()

    @property
    def in_waiting(self):
        with self._lock:
            if self._buffer:
                return len(self._buffer)
            return len(self._chunks[0]) if self._chunks else 0

    def read(self, size):
        with self._lock:
            if self._closed:
                raise OSError("porta fechada")
            if not self._buffer:
                if not self._chunks:
                    time.sleep(self._timeout)
                    return b""
                self._buffer = self._chunks.pop(0)
            chunk = self._buffer[:size]
            self._buffer = self._buffer[size:]
            return chunk

    def close(self):
        with self._lock:
            self._closed = True


def wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def make_processor(settings, events, *, simulator_factory=None, serial_factory=None):
    state = TelemetryState(history_size=200, rate_window_s=60.0, snapshot_points=200)
    processor = TelemetryProcessor(
        settings,
        state,
        emit=lambda event, payload: events.append((event, payload)),
        logger=logging.getLogger("tests.processor"),
        simulator_factory=simulator_factory,
        serial_factory=serial_factory,
    )
    return processor, state


def test_simulation_session_records_csv_and_finishes(tmp_path, settings: Settings, events):
    processor, state = make_processor(
        settings,
        events,
        simulator_factory=lambda config: FakeSimulator(config, count=5),
    )
    status = processor.start_session(
        "simulation",
        {"rate_hz": 200, "duration_s": 10, "apogee_m": 100, "noise": 0},
    )
    assert status["active"] is True
    assert wait_until(lambda: not state.active, timeout=3.0)

    stats = state.stats()
    assert stats["packets_accepted"] == 5
    assert stats["rate_hz"] >= 0.0

    csv_path = settings.data_dir / f"{status['session_id']}.csv"
    assert csv_path.exists()
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 5
    assert all(row["simulated"] == "1" for row in rows)
    assert rows[-1]["validation_status"] == "ok"

    final_status = [payload for event, payload in events if event == "session_status"][-1]
    assert final_status["reason"] == "simulation_complete"
    assert final_status["recording"]["rows"] == 5
    assert any(event == "telemetry_update" for event, _ in events)
    assert processor.current_recording is None
    processor.shutdown()


def test_session_cannot_start_twice_and_invalid_options_are_rejected(tmp_path, settings, events):
    processor, state = make_processor(
        settings,
        events,
        simulator_factory=lambda config: FakeSimulator(config, count=10_000),
    )
    processor.start_session("simulation", {"rate_hz": 100})
    try:
        with pytest.raises(SessionError) as info:
            processor.start_session("simulation", {"rate_hz": 100})
        assert info.value.code == "session_active"

        with pytest.raises(SessionError) as info:
            processor.start_session("simulation", {"apogee_m": 20_000})
        assert info.value.code in {"session_active", "invalid_options"}
    finally:
        processor.stop_session("test")

    with pytest.raises(SessionError) as info:
        processor.start_session("desconhecido")
    assert info.value.code == "invalid_mode"

    with pytest.raises(SessionError) as info:
        processor.start_session(
            "simulation",
            {"apogee_m": 20_000},
        )
    assert info.value.code == "invalid_options"
    assert not state.active


def test_real_mode_reads_serial_and_records_packet(tmp_path, settings, events):
    line = (__import__("json").dumps(valid_payload(packet_id=7)) + "\n").encode("utf-8")
    serial_instances = []

    def serial_factory(**kwargs):
        instance = QuietSerial([line], timeout=0.002)
        serial_instances.append(instance)
        return instance

    processor, state = make_processor(settings, events, serial_factory=serial_factory)
    status = processor.start_session("real", {"port": "COM_TEST", "baudrate": 115200})
    assert status["active"] is True
    assert wait_until(lambda: state.stats()["packets_accepted"] >= 1, timeout=3.0)

    processor.stop_session("test")
    assert not state.active

    csv_path = settings.data_dir / f"{status['session_id']}.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["source"] == "serial"
    assert rows[0]["packet_id"] == "7"
    assert any(
        event == "connection_status" and payload.get("state") == "connected"
        for event, payload in events
    )
    processor.shutdown()


def test_rejected_line_is_persisted_and_counted(tmp_path, settings, events):
    processor, state = make_processor(
        settings,
        events,
        serial_factory=lambda **_: QuietSerial([]),
    )
    status = processor.start_session("real", {"port": "COM_TEST"})
    processor.handle_invalid_line(b'{"bad": true}\n', "malformed_json: teste")
    processor.stop_session("test")

    stats = state.stats()
    assert stats["packets_invalid"] == 1
    rejected_path = settings.data_dir / f"{status['session_id']}_rejected.csv"
    with rejected_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert "malformed_json" in rows[0]["reason"]
    assert any(event == "telemetry_error" for event, _ in events)
    processor.shutdown()
