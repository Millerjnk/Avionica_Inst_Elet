"""Gravação persistente em CSV e listagem de sessões."""

from __future__ import annotations

import csv

from telemetry.recorder import CsvRecorder, list_recordings

from .conftest import make_packet


def test_recorder_writes_valid_and_rejected_rows(tmp_path):
    recorder = CsvRecorder(tmp_path, "sessao-teste", "simulation", flush_interval_s=0)
    path = recorder.start()
    assert path.exists()

    recorder.record(make_packet(packet_id=1, altitude_fused_m=101.0))
    recorder.record(make_packet(packet_id=2, altitude_fused_m=102.0))
    recorder.record_rejected(b'{"packet_id": 3, "bad": "line"}\n', "malformed_json", "serial")
    assert recorder.rows_written == 2
    assert recorder.rejected_rows == 1

    recorder.flush()
    recorder.close()

    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2
    assert rows[0]["session_id"] == "sessao-teste"
    assert rows[0]["mode"] == "simulation"
    assert rows[0]["packet_id"] == "1"
    assert rows[0]["altitude_fused_m"] == "101.000000"
    assert rows[0]["quat_w"] == "1.000000"
    assert rows[0]["validation_status"] == "ok"

    rejected_path = recorder.rejected_path
    with rejected_path.open("r", encoding="utf-8", newline="") as handle:
        rejected = list(csv.DictReader(handle))
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "malformed_json"
    assert "\\n" in rejected[0]["raw"]


def test_duplicate_packets_are_still_persisted(tmp_path):
    from telemetry.state import TelemetryState

    recorder = CsvRecorder(tmp_path, "dup", "real", flush_interval_s=0)
    recorder.start()
    state = TelemetryState()
    state.begin_session("dup", "real")

    packet = make_packet(packet_id=5)
    state.process_packet(packet)
    recorder.record(packet)
    state.process_packet(packet)
    recorder.record(packet)
    recorder.close()

    with recorder.path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["packet_id"] for row in rows] == ["5", "5"]
    assert rows[1]["validation_status"] == "duplicate"


def test_list_recordings_excludes_rejected_files(tmp_path):
    recorder = CsvRecorder(tmp_path, "a", "simulation")
    recorder.start()
    recorder.record(make_packet())
    recorder.close()
    (tmp_path / "b_rejected.csv").write_text("x", encoding="utf-8")

    recordings = list_recordings(tmp_path)
    assert [item["name"] for item in recordings] == ["a.csv"]
    assert recordings[0]["size_bytes"] > 0
    assert list_recordings(tmp_path / "missing") == []


def test_recorder_rejects_writes_before_start_or_after_close(tmp_path):
    recorder = CsvRecorder(tmp_path, "x", "simulation")
    try:
        recorder.record(make_packet())
    except Exception as exc:
        assert "iniciado" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("record deveria falhar antes de start()")

    recorder.start()
    recorder.close()
    try:
        recorder.record(make_packet())
    except Exception as exc:
        assert "encerrado" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("record deveria falhar após close()")
