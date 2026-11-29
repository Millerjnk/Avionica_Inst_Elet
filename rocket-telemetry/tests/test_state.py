"""Sequência, perdas, estado e histórico."""

from __future__ import annotations

import pytest

from telemetry.state import SequenceTracker, TelemetryState

from .conftest import make_packet


def test_sequence_tracker_detects_gaps_duplicates_and_reordering():
    tracker = SequenceTracker()

    assert tracker.observe(10).kind == "accepted"
    outcome = tracker.observe(14)
    assert outcome.kind == "accepted"
    assert outcome.gap == 3

    assert tracker.observe(14).kind == "duplicate"
    assert tracker.observe(12).kind == "out_of_order"
    assert tracker.observe(15).kind == "accepted"


def test_sequence_tracker_large_backward_jump_is_firmware_reset():
    tracker = SequenceTracker(reset_threshold=1000)
    tracker.observe(5000)
    outcome = tracker.observe(1)
    assert outcome.kind == "reset"
    assert "reinício" in outcome.detail
    # Depois do reset a sequência recomeça normalmente.
    assert tracker.observe(2).kind == "accepted"


def test_state_session_reference_relative_altitude_and_stats():
    state = TelemetryState(history_size=50, rate_window_s=60.0, snapshot_points=50)
    state.begin_session("test-session", "simulation")

    outcome, wire = state.process_packet(
        make_packet(packet_id=1, altitude_baro_m=100.0, altitude_fused_m=101.0)
    )
    assert outcome.kind == "accepted"
    assert wire["altitude_relative_m"] == pytest.approx(1.0)

    outcome, wire = state.process_packet(
        make_packet(packet_id=4, altitude_baro_m=110.0, altitude_fused_m=112.0)
    )
    assert outcome.kind == "accepted"
    assert outcome.gap == 2
    assert wire["altitude_relative_m"] == pytest.approx(12.0)

    stats = state.stats()
    assert stats["packets_received"] == 2
    assert stats["packets_accepted"] == 2
    assert stats["packets_lost_estimate"] == 2
    assert stats["packets_loss_rate"] == pytest.approx(0.5)
    assert stats["max_altitude_m"] == pytest.approx(112.0)
    assert stats["max_altitude_relative_m"] == pytest.approx(12.0)
    assert stats["reference_altitude_m"] == pytest.approx(100.0)

    state.mark_stopped("test")
    status = state.session_status()
    assert status["active"] is False
    assert status["session_id"] == "test-session"
    assert status["stopped_reason"] == "test"
    assert status["duration_s"] >= 0.0


def test_duplicates_and_out_of_order_do_not_replace_latest_or_history():
    state = TelemetryState(history_size=20, rate_window_s=60.0, snapshot_points=20)
    state.begin_session("s", "simulation")

    state.process_packet(make_packet(packet_id=1, altitude_fused_m=100.0))
    state.process_packet(make_packet(packet_id=3, altitude_fused_m=120.0))

    outcome, wire = state.process_packet(make_packet(packet_id=3, altitude_fused_m=999.0))
    assert outcome.kind == "duplicate"
    assert wire["validation_status"] == "duplicate"
    assert state.latest()["altitude_fused_m"] == pytest.approx(120.0)

    outcome, wire = state.process_packet(make_packet(packet_id=2, altitude_fused_m=888.0))
    assert outcome.kind == "out_of_order"
    assert wire["validation_status"] == "out_of_order"
    assert state.latest()["altitude_fused_m"] == pytest.approx(120.0)

    snapshot = state.snapshot()
    assert [point["packet_id"] for point in snapshot["history"]] == [1, 3]
    stats = snapshot["stats"]
    assert stats["packets_duplicate"] == 1
    assert stats["packets_out_of_order"] == 1


def test_snapshot_downsampling_keeps_last_point():
    state = TelemetryState(history_size=1000, rate_window_s=60.0, snapshot_points=10)
    state.begin_session("s", "simulation")
    for packet_id in range(1, 101):
        state.process_packet(make_packet(packet_id=packet_id, altitude_fused_m=float(packet_id)))
    snapshot = state.snapshot()
    history = snapshot["history"]
    assert len(history) <= 11
    assert history[-1]["packet_id"] == 100


def test_connection_updates_and_reset():
    state = TelemetryState()
    connection = state.update_connection("serial", state="connected", port="COM9")
    assert connection["state"] == "connected"
    assert state.session_status()["connections"]["serial"]["port"] == "COM9"
    with pytest.raises(ValueError):
        state.update_connection("desconhecida", state="x")

    state.begin_session("a", "real")
    state.reset()
    assert state.session_id is None
    assert state.snapshot()["latest"] is None
