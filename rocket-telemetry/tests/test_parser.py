"""Validação do protocolo e matemática de atitude."""

from __future__ import annotations

import json
import math

import pytest

from telemetry.parser import (
    PacketValidationError,
    Quaternion,
    parse_line,
    parse_mapping,
)
from telemetry.simulator import euler_to_quaternion, rotate_vector_by_quaternion

from .conftest import valid_payload


def test_valid_packet_roundtrip_and_units():
    packet = parse_line(json.dumps(valid_payload()))

    assert packet.packet_id == 1
    assert packet.timestamp_ms == 1000
    assert packet.pressure_hpa == pytest.approx(1000.0)
    assert packet.temperature_c == pytest.approx(22.0)
    assert packet.validation_status == "ok"
    assert packet.missing_fields == ()
    assert packet.accel_magnitude_g == pytest.approx(1.0)
    assert packet.quaternion is not None
    assert packet.quaternion.norm == pytest.approx(1.0)

    wire = packet.to_wire()
    assert wire["accel_magnitude_g"] == pytest.approx(1.0)
    assert wire["quaternion"] == {"w": 1.0, "x": 0.0, "y": 0.0, "z": 0.0}
    assert wire["roll_deg"] == pytest.approx(0.0)
    assert wire["pitch_deg"] == pytest.approx(0.0)
    assert wire["yaw_deg"] == pytest.approx(0.0)


def test_missing_envelope_field_is_rejected():
    payload = valid_payload()
    del payload["packet_id"]
    with pytest.raises(PacketValidationError) as info:
        parse_mapping(payload)
    assert info.value.code == "missing_field"
    assert info.value.field == "packet_id"


def test_missing_sensor_field_is_rejected():
    payload = valid_payload()
    del payload["accel_x_g"]
    with pytest.raises(PacketValidationError) as info:
        parse_mapping(payload)
    assert info.value.code == "missing_field"
    assert "accel_x_g" in info.value.message


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("packet_id", -1),
        ("timestamp_ms", 1.5),
        ("accel_x_g", "1.0"),
        ("pressure_hpa", 50.0),
        ("temperature_c", -200.0),
        ("gyro_x_dps", 10_000.0),
    ],
)
def test_invalid_types_and_ranges_are_rejected(field, value):
    payload = valid_payload(**{field: value})
    with pytest.raises(PacketValidationError) as info:
        parse_mapping(payload)
    assert info.value.code in {"invalid_type", "out_of_range", "invalid_number"}


def test_bool_is_not_accepted_as_number():
    payload = valid_payload(accel_x_g=True)
    with pytest.raises(PacketValidationError) as info:
        parse_mapping(payload)
    assert info.value.code == "invalid_type"


def test_malformed_json_and_empty_lines():
    with pytest.raises(PacketValidationError) as info:
        parse_line("{not json")
    assert info.value.code == "malformed_json"

    with pytest.raises(PacketValidationError) as info:
        parse_line("   \n")
    assert info.value.code == "empty_line"

    with pytest.raises(PacketValidationError) as info:
        parse_line("[1, 2, 3]")
    assert info.value.code == "not_an_object"


def test_line_size_and_encoding_validation():
    with pytest.raises(PacketValidationError) as info:
        parse_line("x" * 64, max_bytes=16)
    assert info.value.code == "line_too_long"

    with pytest.raises(PacketValidationError) as info:
        parse_line(b"\xff\xfe\x00")
    assert info.value.code == "invalid_encoding"


def test_optional_fields_are_reported_as_partial():
    payload = valid_payload()
    for field in ("altitude_baro_m", "altitude_fused_m", "rssi_dbm", "snr_db", "quaternion"):
        del payload[field]
    packet = parse_mapping(payload)
    assert packet.validation_status == "partial"
    assert set(packet.missing_fields) == {
        "altitude_baro_m",
        "altitude_fused_m",
        "rssi_dbm",
        "snr_db",
        "quaternion",
    }
    assert packet.altitude_baro_m is None
    assert packet.quaternion is None


def test_quaternion_missing_components_and_zero_norm_are_rejected():
    payload = valid_payload(quaternion={"w": 1.0, "x": 0.0, "y": 0.0})
    with pytest.raises(PacketValidationError) as info:
        parse_mapping(payload)
    assert info.value.code == "invalid_quaternion"

    payload = valid_payload(quaternion={"w": 0.0, "x": 0.0, "y": 0.0, "z": 0.0})
    with pytest.raises(PacketValidationError) as info:
        parse_mapping(payload)
    assert info.value.code == "invalid_quaternion"


def test_non_unit_quaternion_is_normalized_with_warning():
    payload = valid_payload(quaternion={"w": 2.0, "x": 0.0, "y": 0.0, "z": 0.0})
    packet = parse_mapping(payload)
    assert packet.quaternion == Quaternion(1.0, 0.0, 0.0, 0.0)
    assert any("normalizado" in warning for warning in packet.warnings)


@pytest.mark.parametrize(
    ("roll", "pitch", "yaw"),
    [(0, 0, 0), (30, 0, 0), (0, 45, 0), (0, 0, 90), (20, -35, 120)],
)
def test_euler_quaternion_roundtrip(roll, pitch, yaw):
    q = euler_to_quaternion(roll, pitch, yaw)
    result = q.to_euler_deg()
    assert result[0] == pytest.approx(roll, abs=1e-9)
    assert result[1] == pytest.approx(pitch, abs=1e-9)
    assert result[2] == pytest.approx(yaw, abs=1e-9)


def test_quaternion_rotation_matches_axis_convention():
    # Rotação de +90° em torno de Y leva o eixo do corpo +X (nariz) para -Z
    # no referencial NED, isto é, para cima.
    q = euler_to_quaternion(0.0, 90.0, 0.0)
    rotated = rotate_vector_by_quaternion((1.0, 0.0, 0.0), q)
    assert rotated == pytest.approx((0.0, 0.0, -1.0), abs=1e-9)

    # Rotação de +90° em torno de Z leva +X para +Y (Norte para Leste).
    q = euler_to_quaternion(0.0, 0.0, 90.0)
    rotated = rotate_vector_by_quaternion((1.0, 0.0, 0.0), q)
    assert rotated == pytest.approx((0.0, 1.0, 0.0), abs=1e-9)


def test_accel_magnitude_and_csv_row():
    packet = parse_mapping(valid_payload(accel_x_g=3.0, accel_y_g=4.0, accel_z_g=0.0))
    assert packet.accel_magnitude_g == pytest.approx(5.0)

    row = packet.to_csv_row("sessao-1", "simulation")
    assert row["session_id"] == "sessao-1"
    assert row["mode"] == "simulation"
    assert row["accel_magnitude_g"] == "5.000000"
    assert row["validation_status"] == "ok"
    assert row["simulated"] == 0


def test_limits_cover_simulator_pressure_and_temperature():
    # O simulador não pode gerar valores que o próprio parser rejeitaria.
    for altitude in (0.0, 1_000.0, 5_000.0, 10_000.0, 15_000.0):
        from telemetry.simulator import LAPSE_RATE_K_PER_M, T0_C, pressure_from_altitude

        pressure = pressure_from_altitude(altitude)
        temperature = T0_C - LAPSE_RATE_K_PER_M * altitude
        payload = valid_payload(
            pressure_hpa=pressure,
            temperature_c=temperature,
            altitude_baro_m=altitude,
            altitude_fused_m=altitude,
        )
        packet = parse_mapping(payload)
        assert math.isfinite(packet.pressure_hpa)
