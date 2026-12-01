"""Coerência física e numérica do simulador de voo."""

from __future__ import annotations

import math

import pytest

from telemetry.parser import parse_mapping
from telemetry.simulator import (
    PHASE_COAST,
    PHASE_DESCENT,
    PHASE_LANDED,
    PHASE_PAD,
    PHASE_POWERED,
    FlightSimulator,
    SimulatorConfig,
    altitude_from_pressure,
    angular_velocity_from_quaternions,
    euler_to_quaternion,
    pressure_from_altitude,
)


def _config(**overrides) -> SimulatorConfig:
    values = {
        "sample_rate_hz": 50.0,
        "duration_s": 120.0,
        "target_apogee_m": 300.0,
        "noise_scale": 0.0,
        "pad_time_s": 1.0,
        "burn_time_s": 1.8,
        "hold_after_landing_s": 0.5,
        "seed": 123,
    }
    values.update(overrides)
    return SimulatorConfig(**values)


def test_pressure_altitude_roundtrip():
    for altitude in (0.0, 100.0, 1000.0, 5000.0, 10_000.0, 15_000.0):
        pressure = pressure_from_altitude(altitude)
        assert altitude_from_pressure(pressure) == pytest.approx(altitude, abs=0.5)


def test_vertical_flight_is_physically_coherent():
    simulator = FlightSimulator(_config())
    phases = []
    altitudes = []
    pressures = []
    temperatures = []
    max_specific_force = 0.0
    max_rate = 0.0
    packet_ids = []

    while not simulator.finished:
        sample = simulator.step()
        if sample is None:
            continue
        packet = parse_mapping(sample.payload, simulated=True, flight_phase=sample.flight_phase)
        assert packet.validation_status == "ok", packet.missing_fields

        if not phases or phases[-1] != sample.flight_phase:
            phases.append(sample.flight_phase)
        altitudes.append(packet.altitude_fused_m)
        pressures.append(packet.pressure_hpa)
        temperatures.append(packet.temperature_c)
        packet_ids.append(packet.packet_id)

        max_specific_force = max(max_specific_force, packet.accel_magnitude_g)
        max_rate = max(
            max_rate,
            abs(packet.gyro_x_dps),
            abs(packet.gyro_y_dps),
            abs(packet.gyro_z_dps),
        )
        assert packet.quaternion is not None
        assert packet.quaternion.norm == pytest.approx(1.0, abs=1e-6)

        if sample.flight_phase == PHASE_PAD:
            # Na plataforma, o acelerômetro mede a reação de +1 g no eixo do nariz.
            assert packet.accel_x_g == pytest.approx(1.0, abs=1e-6)
            assert packet.accel_y_g == pytest.approx(0.0, abs=1e-6)
            assert packet.accel_z_g == pytest.approx(0.0, abs=1e-6)

    assert phases == [PHASE_PAD, PHASE_POWERED, PHASE_COAST, PHASE_DESCENT, PHASE_LANDED]
    assert packet_ids == sorted(packet_ids)
    assert max_specific_force < 100.0
    assert max_rate < 5000.0

    apogee = max(altitudes)
    assert apogee == pytest.approx(300.0, rel=0.06)
    assert altitudes[-1] == pytest.approx(0.0, abs=0.2)
    # A pressão mínima ocorre perto do apogeu; no solo, início e fim coincidem.
    assert min(pressures) < pressures[0] - 1.0
    assert pressures[-1] == pytest.approx(pressures[0], abs=1.0)
    # A temperatura do BMP280 cai com a altitude e volta ao valor do solo.
    assert min(temperatures) < temperatures[0] - 0.5
    assert temperatures[-1] == pytest.approx(temperatures[0], abs=0.5)

    # A pressão cai monotonicamente com a altitude (ruído zero).
    for altitude, pressure in zip(altitudes, pressures):
        assert pressure == pytest.approx(pressure_from_altitude(altitude), abs=0.01)


def test_specific_force_is_acceleration_plus_gravity():
    simulator = FlightSimulator(_config(noise_scale=0.0))
    powered = None
    while not simulator.finished:
        sample = simulator.step()
        if sample is None:
            continue
        if sample.flight_phase == PHASE_POWERED:
            powered = parse_mapping(sample.payload, flight_phase=sample.flight_phase)
            break
    assert powered is not None
    # A força específica axial durante a queima é (empuxo - arrasto) / g,
    # sempre maior que 1 g na subida propulsionada.
    assert powered.accel_x_g > 1.0
    assert powered.accel_magnitude_g >= abs(powered.accel_x_g) - 1e-6


def test_packet_loss_creates_sequence_gaps_and_never_duplicates():
    simulator = FlightSimulator(
        _config(packet_loss_probability=0.45, duration_s=60.0, target_apogee_m=120.0)
    )
    received = []
    while not simulator.finished:
        sample = simulator.step()
        if sample is not None:
            received.append(sample.payload["packet_id"])

    assert 0 < len(received) < received[-1]
    assert received == sorted(set(received))
    # Pelo menos uma lacuna deve ter sido criada pela perda simulada.
    assert any(b - a > 1 for a, b in zip(received, received[1:]))


def test_simulator_rejects_invalid_parameters():
    with pytest.raises(Exception):
        SimulatorConfig(sample_rate_hz=0).validate()
    with pytest.raises(Exception):
        SimulatorConfig(target_apogee_m=20_000).validate()
    with pytest.raises(Exception):
        SimulatorConfig(packet_loss_probability=2).validate()


def test_gyro_matches_quaternion_derivative_for_constant_roll_rate():
    # Um giro de 90°/s em torno do eixo X deve aparecer como gyro_x ≈ 90 dps.
    q_previous = euler_to_quaternion(0.0, 0.0, 0.0)
    q_current = euler_to_quaternion(9.0, 0.0, 0.0)
    rate = angular_velocity_from_quaternions(q_previous, q_current, 0.1)
    assert rate[0] == pytest.approx(90.0, rel=1e-6)
    assert rate[1] == pytest.approx(0.0, abs=1e-6)
    assert rate[2] == pytest.approx(0.0, abs=1e-6)
    assert all(math.isfinite(component) for component in rate)
