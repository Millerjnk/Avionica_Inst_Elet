"""Leitura serial: buffer, linhas inválidas, reconexão e encerramento."""

from __future__ import annotations

import json
import threading
import time

from telemetry.serial_reader import SerialTelemetryReader, list_serial_ports

from .conftest import valid_payload


class FakeSerial:
    def __init__(self, chunks, *, read_timeout_s=0.002):
        self._chunks = list(chunks)
        self._buffer = b""
        self._closed = False
        self._timeout = read_timeout_s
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


def test_reads_split_lines_and_reports_invalid_payloads():
    line = json.dumps(valid_payload(packet_id=11)) + "\n"
    encoded = line.encode("utf-8")
    chunks = [encoded[:17], encoded[17:], b'{"packet_id": 99, "oops":\n']

    packets = []
    invalid = []
    statuses = []
    reader = SerialTelemetryReader(
        "COM_TEST",
        timeout_s=0.05,
        reconnect_initial_s=0.2,
        reconnect_max_s=0.2,
        on_packet=packets.append,
        on_invalid=lambda raw, reason: invalid.append((raw, reason)),
        on_status=statuses.append,
        serial_factory=lambda **_: FakeSerial(chunks),
    )
    reader.start()
    deadline = time.time() + 3.0
    while time.time() < deadline and not (packets and invalid):
        time.sleep(0.02)
    reader.stop()
    reader.join(2.0)

    assert len(packets) == 1
    assert packets[0].packet_id == 11
    assert len(invalid) == 1
    assert invalid[0][0].startswith(b'{"packet_id": 99')
    assert any(item.get("state") == "connected" for item in statuses)
    assert any(item.get("state") == "disconnected" for item in statuses)
    assert not reader.is_alive


def test_connection_failure_emits_reconnecting_and_stops_cleanly():
    statuses = []

    def failing_factory(**_):
        raise OSError("porta inexistente")

    reader = SerialTelemetryReader(
        "COM_NONE",
        reconnect_initial_s=0.2,
        reconnect_max_s=0.2,
        on_packet=lambda packet: None,
        on_status=statuses.append,
        serial_factory=failing_factory,
    )
    reader.start()
    deadline = time.time() + 2.0
    while time.time() < deadline and not any(
        item.get("state") == "reconnecting" for item in statuses
    ):
        time.sleep(0.02)
    assert any(item.get("state") == "reconnecting" for item in statuses)
    assert any("porta inexistente" in item.get("message", "") for item in statuses)

    reader.stop()
    reader.join(2.0)
    assert not reader.is_alive


def test_empty_port_is_rejected():
    try:
        SerialTelemetryReader("", on_packet=lambda packet: None)
    except Exception as exc:
        assert "porta" in str(exc).lower()
    else:  # pragma: no cover
        raise AssertionError("porta vazia deveria falhar")


def test_list_serial_ports_returns_a_list():
    ports = list_serial_ports()
    assert isinstance(ports, list)
    for port in ports:
        assert "device" in port
