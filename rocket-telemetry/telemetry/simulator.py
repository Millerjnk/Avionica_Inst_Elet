"""Simulador de voo fisicamente coerente para desenvolvimento sem hardware.

O modelo é deliberadamente simplificado: dinâmica vertical 1-D (subida,
apogeu, descida com paraquedas), arrasto quadrático, atmosfera padrão
aproximada e atitude gerada por ângulos de Euler convertidos para quatérnion.
A aceleração medida pelo acelerômetro é a força específica (``a - g``), não a
aceleração inercial, e o giroscópio é derivado numericamente da variação do
quatérnion — mantendo coerência entre orientação, taxa angular e aceleração.

Os dados gerados são marcados como simulados (``simulated=True``) em todas as
camadas e nunca devem ser confundidos com medições reais.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any

from .parser import GRAVITY_STANDARD_MPS2, Quaternion

P0_HPA = 1013.25
T0_C = 22.0
LAPSE_RATE_K_PER_M = 0.0065
BAROMETRIC_EXPONENT = 5.25588

PHASE_PAD = "PAD"
PHASE_POWERED = "POWERED"
PHASE_COAST = "COAST"
PHASE_DESCENT = "DESCENT"
PHASE_LANDED = "LANDED"

PHASE_LABELS = {
    PHASE_PAD: "Na plataforma",
    PHASE_POWERED: "Subida propulsionada",
    PHASE_COAST: "Subida por inércia",
    PHASE_DESCENT: "Descida",
    PHASE_LANDED: "Pouso",
}


class SimulatorError(RuntimeError):
    """Parâmetros de simulação inválidos ou falha interna."""


@dataclass
class SimulatorConfig:
    sample_rate_hz: float = 20.0
    duration_s: float = 180.0
    target_apogee_m: float = 1000.0
    noise_scale: float = 1.0
    packet_loss_probability: float = 0.0
    seed: int | None = None

    pad_time_s: float = 3.0
    burn_time_s: float = 3.2
    hold_after_landing_s: float = 6.0
    body_drag_k: float = 0.00008
    parachute_drag_k: float = 0.055
    ground_temperature_c: float = T0_C
    ground_pressure_hpa: float = P0_HPA

    def validate(self) -> None:
        if not 1.0 <= self.sample_rate_hz <= 200.0:
            raise SimulatorError("frequência de simulação deve estar entre 1 e 200 Hz")
        if not 1.0 <= self.duration_s <= 3600.0:
            raise SimulatorError("duração deve estar entre 1 e 3600 s")
        if not 10.0 <= self.target_apogee_m <= 15_000.0:
            raise SimulatorError("apogeu alvo deve estar entre 10 e 15000 m")
        if not 0.0 <= self.noise_scale <= 5.0:
            raise SimulatorError("ruído deve estar entre 0 e 5")
        if not 0.0 <= self.packet_loss_probability <= 1.0:
            raise SimulatorError("probabilidade de perda deve estar entre 0 e 1")
        if self.pad_time_s < 0 or self.burn_time_s <= 0:
            raise SimulatorError("tempos de plataforma/queima inválidos")


@dataclass(frozen=True)
class SimulatedSample:
    payload: dict[str, Any]
    flight_phase: str


def pressure_from_altitude(altitude_m: float, p0_hpa: float = P0_HPA) -> float:
    """Atmosfera padrão simplificada (troposfera)."""

    base = max(0.0, 1.0 - (LAPSE_RATE_K_PER_M * altitude_m) / 288.15)
    return p0_hpa * (base**BAROMETRIC_EXPONENT)


def altitude_from_pressure(pressure_hpa: float, p0_hpa: float = P0_HPA) -> float:
    ratio = max(1e-6, pressure_hpa / p0_hpa)
    return (44330.0) * (1.0 - ratio ** (1.0 / BAROMETRIC_EXPONENT))


def euler_to_quaternion(roll_deg: float, pitch_deg: float, yaw_deg: float) -> Quaternion:
    """Converte (roll, pitch, yaw) Z-Y-X intrínseco para quatérnion corpo->NED."""

    roll = math.radians(roll_deg) * 0.5
    pitch = math.radians(pitch_deg) * 0.5
    yaw = math.radians(yaw_deg) * 0.5
    cr, sr = math.cos(roll), math.sin(roll)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)

    return Quaternion(
        w=cr * cp * cy + sr * sp * sy,
        x=sr * cp * cy - cr * sp * sy,
        y=cr * sp * cy + sr * cp * sy,
        z=cr * cp * sy - sr * sp * cy,
    )


def rotate_vector_by_quaternion(vector: tuple[float, float, float], q: Quaternion) -> tuple[float, float, float]:
    """Rotação ativa ``v' = q * v * q^-1`` (q corpo->mundo)."""

    q = q.normalized()
    vx, vy, vz = vector
    # t = 2 * (q_vec x v)
    tx = 2.0 * (q.y * vz - q.z * vy)
    ty = 2.0 * (q.z * vx - q.x * vz)
    tz = 2.0 * (q.x * vy - q.y * vx)
    # v' = v + w*t + q_vec x t
    return (
        vx + q.w * tx + (q.y * tz - q.z * ty),
        vy + q.w * ty + (q.z * tx - q.x * tz),
        vz + q.w * tz + (q.x * ty - q.y * tx),
    )


def quaternion_multiply(a: Quaternion, b: Quaternion) -> Quaternion:
    return Quaternion(
        w=a.w * b.w - a.x * b.x - a.y * b.y - a.z * b.z,
        x=a.w * b.x + a.x * b.w + a.y * b.z - a.z * b.y,
        y=a.w * b.y - a.x * b.z + a.y * b.w + a.z * b.x,
        z=a.w * b.z + a.x * b.y - a.y * b.x + a.z * b.w,
    )


def conjugate(q: Quaternion) -> Quaternion:
    return Quaternion(q.w, -q.x, -q.y, -q.z)


def angular_velocity_from_quaternions(
    q_previous: Quaternion | None,
    q_current: Quaternion,
    dt: float,
) -> tuple[float, float, float]:
    """Taxa angular no referencial do corpo (graus/s) a partir de Δq."""

    if q_previous is None or dt <= 0:
        return (0.0, 0.0, 0.0)
    q_delta = quaternion_multiply(conjugate(q_previous.normalized()), q_current.normalized())
    if q_delta.w < 0:
        q_delta = Quaternion(-q_delta.w, -q_delta.x, -q_delta.y, -q_delta.z)
    vector_norm = math.sqrt(q_delta.x**2 + q_delta.y**2 + q_delta.z**2)
    if vector_norm < 1e-9:
        return (0.0, 0.0, 0.0)
    angle = 2.0 * math.atan2(vector_norm, max(-1.0, min(1.0, q_delta.w)))
    scale = math.degrees(angle / dt) / vector_norm
    return (q_delta.x * scale, q_delta.y * scale, q_delta.z * scale)


class FlightSimulator:
    """Gerador determinístico (com semente opcional) de um voo completo."""

    def __init__(self, config: SimulatorConfig | None = None):
        self.config = config or SimulatorConfig()
        self.config.validate()
        self._rng = random.Random(self.config.seed)
        self._dt = 1.0 / self.config.sample_rate_hz
        self._thrust_accel_mps2 = self._calibrate_thrust(self.config.target_apogee_m)

        self._t = 0.0
        self._altitude_m = 0.0
        self._velocity_mps = 0.0
        self._phase = PHASE_PAD
        self._apogee_time_s: float | None = None
        self._landing_time_s: float | None = None
        self._retired = False

        self._packet_id = 0
        initial_q = self._attitude(0.0, PHASE_PAD)
        self._previous_quaternion: Quaternion | None = initial_q
        self._current_quaternion = initial_q
        self._last_angular_rate = (0.0, 0.0, 0.0)

    # ------------------------------------------------------------------
    # Propriedades de acompanhamento
    # ------------------------------------------------------------------
    @property
    def elapsed_s(self) -> float:
        return self._t

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def altitude_m(self) -> float:
        return self._altitude_m

    @property
    def finished(self) -> bool:
        if self._retired:
            return True
        if self._t >= self.config.duration_s:
            return True
        if (
            self._landing_time_s is not None
            and self._t >= self._landing_time_s + self.config.hold_after_landing_s
        ):
            return True
        return False

    @property
    def calibrations(self) -> dict[str, float]:
        return {
            "thrust_accel_mps2": self._thrust_accel_mps2,
            "thrust_accel_g": self._thrust_accel_mps2 / GRAVITY_STANDARD_MPS2,
        }

    # ------------------------------------------------------------------
    # Geração
    # ------------------------------------------------------------------
    def step(self, dt: float | None = None) -> SimulatedSample | None:
        """Avança a simulação e retorna uma amostra, ou ``None`` em perda simulada."""

        if self._retired:
            return None
        step_dt = self._dt if dt is None else max(1e-6, float(dt))
        self._advance(step_dt)

        self._packet_id += 1
        payload = self._build_payload()
        self._current_quaternion = Quaternion(
            float(payload["quaternion"]["w"]),
            float(payload["quaternion"]["x"]),
            float(payload["quaternion"]["y"]),
            float(payload["quaternion"]["z"]),
        )

        if self.config.packet_loss_probability > 0:
            if self._rng.random() < self.config.packet_loss_probability:
                self._retired = self.finished
                return None

        sample = SimulatedSample(payload=payload, flight_phase=self._phase)
        self._retired = self.finished
        return sample

    def _advance(self, dt: float) -> None:
        self._t += dt

        if self._phase == PHASE_LANDED:
            self._altitude_m = 0.0
            self._velocity_mps = 0.0
            self._previous_quaternion = self._current_quaternion
            self._current_quaternion = self._attitude(self._t, self._phase)
            return

        if self._phase == PHASE_PAD:
            if self._t >= self.config.pad_time_s:
                self._phase = PHASE_POWERED
            else:
                self._previous_quaternion = self._current_quaternion
                self._current_quaternion = self._attitude(self._t, self._phase)
                return

        if self._phase == PHASE_POWERED and self._t >= self.config.pad_time_s + self.config.burn_time_s:
            self._phase = PHASE_COAST

        acceleration = self._vertical_acceleration(self._velocity_mps)
        self._velocity_mps += acceleration * dt
        self._altitude_m += self._velocity_mps * dt

        if self._phase in (PHASE_POWERED, PHASE_COAST) and self._velocity_mps <= 0.0:
            self._phase = PHASE_COAST
            self._apogee_time_s = self._t

        if self._altitude_m <= 0.0 and self._phase in (PHASE_COAST, PHASE_DESCENT) and self._t > self.config.pad_time_s:
            self._altitude_m = 0.0
            self._velocity_mps = 0.0
            self._phase = PHASE_LANDED
            self._landing_time_s = self._t

        if self._phase == PHASE_COAST and self._velocity_mps < 0.0:
            self._phase = PHASE_DESCENT

        self._previous_quaternion = self._current_quaternion
        self._current_quaternion = self._attitude(self._t, self._phase)

    def _vertical_acceleration(self, velocity_mps: float) -> float:
        """Aceleração inercial vertical, positiva para cima (m/s²)."""

        g = GRAVITY_STANDARD_MPS2
        drag = self.config.body_drag_k * velocity_mps * abs(velocity_mps)
        if self._phase == PHASE_POWERED:
            return self._thrust_accel_mps2 - g - drag
        if self._phase == PHASE_COAST:
            return -g - drag
        if self._phase == PHASE_DESCENT:
            chute_drag = self.config.parachute_drag_k * velocity_mps * abs(velocity_mps)
            return -g - chute_drag
        return 0.0

    def _attitude(self, t: float, phase: str) -> Quaternion:
        """Atitude coerente com a fase; na plataforma o foguete fica vertical."""

        if phase == PHASE_PAD:
            # Antes do lançamento o veículo permanece vertical e estático.
            return euler_to_quaternion(0.0, 90.0, 0.0).normalized()

        if phase == PHASE_LANDED:
            # Congela a atitude do instante do pouso. Uma mudança abrupta para
            # uma pose "deitada" geraria uma taxa angular fisicamente absurda.
            landing_t = self._landing_time_s if self._landing_time_s is not None else t
            return self._flight_attitude(landing_t, PHASE_DESCENT)

        return self._flight_attitude(t, phase)

    def _flight_attitude(self, t: float, phase: str) -> Quaternion:
        """Atitude durante o voo (POWERED, COAST ou DESCENT)."""

        flight_t = max(0.0, t - self.config.pad_time_s)
        burn = self.config.burn_time_s

        # Rotação longitudinal (roll em torno do eixo do nariz) e oscilações
        # laterais suaves. O yaw deriva lentamente, como esperado sem magnetômetro.
        if phase == PHASE_POWERED:
            roll = 18.0 * min(flight_t, burn)
        elif phase == PHASE_COAST:
            roll = 18.0 * burn + 3.0 * max(0.0, flight_t - burn)
        else:
            apogee_flight_t = (
                max(0.0, self._apogee_time_s - self.config.pad_time_s)
                if self._apogee_time_s is not None
                else flight_t
            )
            roll = 18.0 * burn + 3.0 * max(0.0, apogee_flight_t - burn)
            roll += 8.0 * max(0.0, flight_t - apogee_flight_t)

        tilt_amplitude = 1.0 + 1.5 * min(1.0, flight_t / 12.0)
        if phase == PHASE_DESCENT:
            tilt_amplitude += 4.0
        pitch = 90.0 + tilt_amplitude * math.sin(0.85 * t) + 0.2 * math.sin(0.31 * t)
        yaw = 0.02 * flight_t + 0.4 * math.sin(0.17 * t)

        return euler_to_quaternion(roll, pitch, yaw).normalized()

    def _build_payload(self) -> dict[str, Any]:
        scale = self.config.noise_scale
        g = GRAVITY_STANDARD_MPS2
        phase = self._phase

        if phase == PHASE_PAD or phase == PHASE_LANDED:
            acceleration_up = 0.0
        elif phase == PHASE_POWERED:
            acceleration_up = self._thrust_accel_mps2 - g - self.config.body_drag_k * self._velocity_mps * abs(self._velocity_mps)
        elif phase == PHASE_COAST:
            acceleration_up = -g - self.config.body_drag_k * self._velocity_mps * abs(self._velocity_mps)
        else:
            acceleration_up = -g - self.config.parachute_drag_k * self._velocity_mps * abs(self._velocity_mps)

        q_clean = self._attitude(self._t, phase)
        # Ruído pequeno e explícito na atitude, normalizado em seguida.
        q_noisy = Quaternion(
            q_clean.w + self._rng.gauss(0.0, 0.0008 * scale),
            q_clean.x + self._rng.gauss(0.0, 0.0008 * scale),
            q_clean.y + self._rng.gauss(0.0, 0.0008 * scale),
            q_clean.z + self._rng.gauss(0.0, 0.0008 * scale),
        ).normalized()

        angular_rate = angular_velocity_from_quaternions(
            self._previous_quaternion, q_noisy, self._dt
        )
        if scale > 0:
            angular_rate = tuple(
                rate + self._rng.gauss(0.0, 0.25 * scale) for rate in angular_rate
            )

        # Força específica no referencial NED (Z para baixo): a - g.
        specific_world = (0.0, 0.0, -(acceleration_up + g))
        specific_body = rotate_vector_by_quaternion(specific_world, conjugate(q_noisy))
        vibration = 0.0
        if phase == PHASE_POWERED:
            vibration = 0.04 * scale
        accel = tuple(
            component / g + self._rng.gauss(0.0, 0.008 * scale + vibration)
            for component in specific_body
        )

        pressure_noise = self._rng.gauss(0.0, 0.06 * scale)
        pressure = pressure_from_altitude(
            self._altitude_m, self.config.ground_pressure_hpa
        ) + pressure_noise
        barometric_altitude = altitude_from_pressure(
            pressure, self.config.ground_pressure_hpa
        )
        fused_altitude = self._altitude_m + self._rng.gauss(0.0, 0.10 * scale)
        temperature = (
            self.config.ground_temperature_c
            - LAPSE_RATE_K_PER_M * self._altitude_m
            + self._rng.gauss(0.0, 0.08 * scale)
        )

        rssi = -70.0 - 0.004 * self._altitude_m + self._rng.gauss(0.0, 2.0 * scale)
        snr = 9.0 - 0.001 * self._altitude_m + self._rng.gauss(0.0, 0.8 * scale)

        return {
            "packet_id": self._packet_id,
            "timestamp_ms": int(round(self._t * 1000.0)),
            "pressure_hpa": round(pressure, 4),
            "temperature_c": round(temperature, 3),
            "altitude_baro_m": round(barometric_altitude, 3),
            "altitude_fused_m": round(fused_altitude, 3),
            "accel_x_g": round(accel[0], 5),
            "accel_y_g": round(accel[1], 5),
            "accel_z_g": round(accel[2], 5),
            "gyro_x_dps": round(angular_rate[0], 4),
            "gyro_y_dps": round(angular_rate[1], 4),
            "gyro_z_dps": round(angular_rate[2], 4),
            "quaternion": {key: round(value, 7) for key, value in q_noisy.to_dict().items()},
            "rssi_dbm": round(max(-140.0, min(0.0, rssi)), 2),
            "snr_db": round(max(-20.0, min(30.0, snr)), 2),
        }

    # ------------------------------------------------------------------
    # Calibração do empuxo para o apogeu alvo
    # ------------------------------------------------------------------
    def _calibrate_thrust(self, target_apogee_m: float) -> float:
        low = GRAVITY_STANDARD_MPS2 * 1.02
        high = GRAVITY_STANDARD_MPS2 * 40.0

        low_apogee = self._estimate_apogee(low)
        high_apogee = self._estimate_apogee(high)
        if target_apogee_m <= low_apogee:
            return low
        if target_apogee_m >= high_apogee:
            return high

        for _ in range(48):
            mid = 0.5 * (low + high)
            apogee = self._estimate_apogee(mid)
            if apogee < target_apogee_m:
                low = mid
            else:
                high = mid
        return 0.5 * (low + high)

    def _estimate_apogee(self, thrust_accel: float) -> float:
        dt = 0.01
        t = 0.0
        altitude = 0.0
        velocity = 0.0
        phase = PHASE_PAD
        max_altitude = 0.0

        while t < 600.0:
            t += dt
            if phase == PHASE_PAD:
                if t >= self.config.pad_time_s:
                    phase = PHASE_POWERED
                else:
                    continue
            if phase == PHASE_POWERED and t >= self.config.pad_time_s + self.config.burn_time_s:
                phase = PHASE_COAST
            if phase == PHASE_POWERED:
                acceleration = thrust_accel - GRAVITY_STANDARD_MPS2
            else:
                acceleration = -GRAVITY_STANDARD_MPS2
            acceleration -= self.config.body_drag_k * velocity * abs(velocity)
            velocity += acceleration * dt
            altitude += velocity * dt
            max_altitude = max(max_altitude, altitude)
            if phase == PHASE_COAST and velocity <= 0.0:
                break
            if altitude < -10.0:
                break
        return max_altitude
