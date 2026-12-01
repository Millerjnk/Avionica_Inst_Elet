"""Rotas REST, exportação e integração Socket.IO."""

from __future__ import annotations

import csv
import time

from telemetry.recorder import CsvRecorder

from .conftest import make_packet


def test_health_config_status_and_initial_pages(app_bundle):
    app, _socketio, _processor = app_bundle
    client = app.test_client()

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.get_json()["status"] == "ok"
    assert health.get_json()["session_active"] is False

    config = client.get("/api/config").get_json()
    assert config["render_hz"] == 10
    assert config["protocol_version"] == "1.0"
    assert "simulator_defaults" in config

    status = client.get("/api/status").get_json()
    assert "history" not in status
    assert status["session"]["active"] is False

    assert client.get("/api/serial/ports").status_code == 200
    assert client.get("/api/sessions").get_json() == {"sessions": []}

    page = client.get("/")
    assert page.status_code == 200
    assert b"GROUND STATION" in page.data
    assert b"vendor/socket.io.min.js" in page.data


def test_csv_export_and_path_validation(app_bundle, settings):
    app, _socketio, _processor = app_bundle
    client = app.test_client()

    recorder = CsvRecorder(settings.data_dir, "manual-session", "simulation", flush_interval_s=0)
    recorder.start()
    recorder.record(make_packet(packet_id=1))
    recorder.record(make_packet(packet_id=2))
    recorder.close()

    listing = client.get("/api/sessions").get_json()["sessions"]
    assert [item["name"] for item in listing] == ["manual-session.csv"]

    response = client.get("/api/export")
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    text = response.data.decode("utf-8")
    rows = list(csv.DictReader(text.splitlines()))
    assert [row["packet_id"] for row in rows] == ["1", "2"]

    explicit = client.get("/api/export?session_id=manual-session.csv")
    assert explicit.status_code == 200
    assert explicit.data == response.data
    response.close()
    explicit.close()

    assert client.get("/api/export?session_id=../secret").status_code == 400
    assert client.get("/api/export?session_id=manual-session_rejected.csv").status_code == 400
    assert client.get("/api/export?session_id=inexistente").status_code == 404


def test_export_without_recordings_returns_404(app_bundle):
    app, _socketio, _processor = app_bundle
    response = app.test_client().get("/api/export")
    assert response.status_code == 404
    assert "nenhuma sessão" in response.get_json()["error"]


def test_socketio_snapshot_and_simulation_session(app_bundle):
    app, socketio, processor = app_bundle
    client = socketio.test_client(app)
    assert client.is_connected()

    initial = client.get_received()
    assert any(item["name"] == "telemetry_snapshot" for item in initial)

    ack = client.emit(
        "start_session",
        {
            "mode": "simulation",
            "options": {"rate_hz": 100, "duration_s": 1, "apogee_m": 100, "noise": 0},
        },
        callback=True,
    )
    assert ack["ok"] is True

    received = []
    deadline = time.time() + 5.0
    while time.time() < deadline:
        for item in client.get_received():
            received.append(item)
        final = [
            item
            for item in received
            if item["name"] == "session_status"
            and item["args"][0].get("reason") == "simulation_complete"
        ]
        if final:
            break
        time.sleep(0.03)

    names = [item["name"] for item in received]
    assert "telemetry_update" in names
    assert "connection_status" in names
    assert "session_status" in names
    updates = [item for item in received if item["name"] == "telemetry_update"]
    assert updates
    assert updates[-1]["args"][0]["stats"]["packets_accepted"] > 0
    assert processor.state.active is False

    client.disconnect()
    assert client.is_connected() is False


def test_socketio_rejects_second_session_and_reports_error(app_bundle):
    app, socketio, processor = app_bundle
    client = socketio.test_client(app)
    client.get_received()

    first = client.emit(
        "start_session",
        {"mode": "simulation", "options": {"rate_hz": 100, "duration_s": 180}},
        callback=True,
    )
    assert first["ok"] is True

    try:
        second = client.emit(
            "start_session",
            {"mode": "simulation", "options": {"rate_hz": 100, "duration_s": 180}},
            callback=True,
        )
        assert second["ok"] is False
        assert second["code"] == "session_active"
    finally:
        stopped = client.emit("stop_session", {}, callback=True)
        assert stopped["ok"] is True
    assert processor.state.active is False
    client.disconnect()
