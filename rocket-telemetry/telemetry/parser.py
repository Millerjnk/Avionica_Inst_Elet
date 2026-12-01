"""Protocolo de telemetria, validação e matemática de quatérnions.

Contrato do protocolo (versão 1.1)
-----------------------------------
Dois formatos de linha são aceitos, uma mensagem por linha (``\\n``):

1) JSON (formato original)
Campos obrigatórios de envelope:
    packet_id     int >= 0
    timestamp_ms  int >= 0 (timestamp do dispositivo, em milissegundos)

Campos obrigatórios de sensores (MPU6050/MPU9250):
    accel_x_g, accel_y_g, accel_z_g
    gyro_x_dps, gyro_y_dps, gyro_z_dps

Campos obrigatórios de sensores (BMP280):
    pressure_hpa, temperature_c

Campos opcionais (ausentes viram ``None`` / "indisponível"):
    altitude_baro_m, altitude_fused_m, quaternion {w,x,y,z},
    rssi_dbm, snr_db

2) Quadro texto ``$DL`` (firmware ESP-NOW Long Range)
    $DL,pid,t_ms,press_Pa,temp_C,altBaro_m,altKalman_m,
        ax,ay,az (m/s²), gx,gy,gz (rad/s), qw,qx,qy,qz *HH
    HH = XOR hexadecimal dos caracteres entre '$' e '*'.
    O parser converte as unidades (Pa->hPa, m/s²->g, rad/s->dps) e o
    quatérnion (mundo z-para-cima -> NED/FRD).

Convenção de eixos e atitude
----------------------------
* Referencial inercial: NED (North-East-Down), destro.
* Referencial do corpo: FRD (Forward-Right-Down), destro.
* Quatérnion ``q = (w, x, y, z)`` representa a rotação ativa do corpo para
  o referencial NED (``v_ned = R(q) * v_body``). Portanto o quatérnion NÃO é
  uma posição.
* Roll/pitch/yaw são extraídos na convenção aeronáutica Z-Y-X intrínseca
  (yaw em torno de Z, pitch em torno de Y, roll em torno de X).

O sensor não possui magnetômetro em uso. O yaw estimado a bordo tende a
derivar; o dashboard apenas visualiza o valor recebido, sem corrigir essa
limitação.
"""

from __future__ import annotations
import re
import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

DEFAULT_MAX_LINE_BYTES = 4096

#: Campos numéricos opcionais e seus limites físicos generosos de sanidade.
NUMERIC_LIMITS: dict[str, tuple[float, float]] = {
    "pressure_hpa": (100.0, 1200.0),
    "temperature_c": (-80.0, 150.0),
    "altitude_baro_m": (-1000.0, 100_000.0),
    "altitude_fused_m": (-1000.0, 100_000.0),
    "accel_x_g": (-100.0, 100.0),
    "accel_y_g": (-100.0, 100.0),
    "accel_z_g": (-100.0, 100.0),
    "gyro_x_dps": (-5000.0, 5000.0),
    "gyro_y_dps": (-5000.0, 5000.0),
    "gyro_z_dps": (-5000.0, 5000.0),
    "altitude_relative_m": (-10_000.0, 100_000.0),
    "rssi_dbm": (-150.0, 20.0),
    "snr_db": (-50.0, 50.0),
}

REQUIRED_ENVELOPE_FIELDS = ("packet_id", "timestamp_ms")
REQUIRED_SENSOR_FIELDS = (
    "pressure_hpa",
    "temperature_c",
    "accel_x_g",
    "accel_y_g",
    "accel_z_g",
    "gyro_x_dps",
    "gyro_y_dps",
    "gyro_z_dps",
)
OPTIONAL_FIELDS = (
    "altitude_baro_m",
    "altitude_fused_m",
)
ALL_SENSOR_FIELDS = REQUIRED_SENSOR_FIELDS + OPTIONAL_FIELDS
LINK_FIELDS = ("rssi_dbm", "snr_db")

GRAVITY_STANDARD_MPS2 = 9.80665
RAD2DEG = 180.0 / math.pi
_DL_FRAME_RE = re.compile(r"\$DL,[^$*\r\n]*\*[0-9A-Fa-f]{2}")

class PacketValidationError(ValueError):
    """Erro de validação de um pacote de telemetria."""

    def __init__(self, message: str, code: str = "invalid_packet", field: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.field = field

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "field": self.field}


@dataclass(frozen=True)
class Quaternion:
    """Quatérnion unitário (w, x, y, z)."""

    w: float
    x: float
    y: float
    z: float

    @property
    def norm(self) -> float:
        return math.sqrt(self.w * self.w + self.x * self.x + self.y * self.y + self.z * self.z)

    def normalized(self) -> "Quaternion":
        norm = self.norm
        if not math.isfinite(norm) or norm < 1e-9:
            raise ValueError("quaternion com norma nula ou não finita")
        return Quaternion(self.w / norm, self.x / norm, self.y / norm, self.z / norm)

    def to_dict(self) -> dict[str, float]:
        return {"w": self.w, "x": self.x, "y": self.y, "z": self.z}

    def to_euler_deg(self) -> tuple[float, float, float]:
        """Retorna (roll, pitch, yaw) em graus, convenção Z-Y-X intrínseca."""

        q = self.normalized()
        w, x, y, z = q.w, q.x, q.y, q.z

        sinr_cosp = 2.0 * (w * x + y * z)
        cosr_cosp = 1.0 - 2.0 * (x * x + y * y)
        roll = math.atan2(sinr_cosp, cosr_cosp)

        sinp = 2.0 * (w * y - z * x)
        sinp = max(-1.0, min(1.0, sinp))
        pitch = math.asin(sinp)

        siny_cosp = 2.0 * (w * z + x * y)
        cosy_cosp = 1.0 - 2.0 * (y * y + z * z)
        yaw = math.atan2(siny_cosp, cosy_cosp)

        return (math.degrees(roll), math.degrees(pitch), math.degrees(yaw))


@dataclass
class TelemetryPacket:
    """Pacote validado e normalizado."""

    packet_id: int
    timestamp_ms: int

    pressure_hpa: float | None = None
    temperature_c: float | None = None
    altitude_baro_m: float | None = None
    altitude_fused_m: float | None = None

    accel_x_g: float | None = None
    accel_y_g: float | None = None
    accel_z_g: float | None = None

    gyro_x_dps: float | None = None
    gyro_y_dps: float | None = None
    gyro_z_dps: float | None = None

    quaternion: Quaternion | None = None
    rssi_dbm: float | None = None
    snr_db: float | None = None

    # Metadados de execução (não fazem parte do JSON recebido do firmware).
    source: str = "serial"
    simulated: bool = False
    flight_phase: str | None = None
    validation_status: str = "ok"
    missing_fields: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    altitude_relative_m: float | None = None
    elapsed_s: float = 0.0
    received_at: str = ""
    received_at_ms: int = 0

    @property
    def accel_magnitude_g(self) -> float | None:
        if self.accel_x_g is None or self.accel_y_g is None or self.accel_z_g is None:
            return None
        return math.sqrt(
            self.accel_x_g**2 + self.accel_y_g**2 + self.accel_z_g**2
        )

    def euler_deg(self) -> tuple[float | None, float | None, float | None]:
        if self.quaternion is None:
            return (None, None, None)
        return self.quaternion.to_euler_deg()

    def to_wire(self) -> dict[str, Any]:
        """Representação JSON-safe para Socket.IO e histórico."""

        roll, pitch, yaw = self.euler_deg()
        return {
            "packet_id": self.packet_id,
            "timestamp_ms": self.timestamp_ms,
            "pressure_hpa": self.pressure_hpa,
            "temperature_c": self.temperature_c,
            "altitude_baro_m": self.altitude_baro_m,
            "altitude_fused_m": self.altitude_fused_m,
            "altitude_relative_m": self.altitude_relative_m,
            "accel_x_g": self.accel_x_g,
            "accel_y_g": self.accel_y_g,
            "accel_z_g": self.accel_z_g,
            "accel_magnitude_g": self.accel_magnitude_g,
            "gyro_x_dps": self.gyro_x_dps,
            "gyro_y_dps": self.gyro_y_dps,
            "gyro_z_dps": self.gyro_z_dps,
            "quaternion": self.quaternion.to_dict() if self.quaternion else None,
            "roll_deg": roll,
            "pitch_deg": pitch,
            "yaw_deg": yaw,
            "flight_phase": self.flight_phase,
            "source": self.source,
            "simulated": self.simulated,
            "validation_status": self.validation_status,
            "missing_fields": list(self.missing_fields),
            "warnings": list(self.warnings),
            "elapsed_s": round(self.elapsed_s, 3),
            "received_at": self.received_at,
            "received_at_ms": self.received_at_ms,
        }

    def to_csv_row(self, session_id: str, mode: str) -> dict[str, Any]:
        """Linha plana para o arquivo CSV da sessão."""

        roll, pitch, yaw = self.euler_deg()
        magnitude = self.accel_magnitude_g
        return {
            "session_id": session_id,
            "mode": mode,
            "source": self.source,
            "packet_id": self.packet_id,
            "timestamp_ms": self.timestamp_ms,
            "received_at": self.received_at,
            "received_at_ms": self.received_at_ms,
            "elapsed_s": f"{self.elapsed_s:.3f}",
            "validation_status": self.validation_status,
            "missing_fields": "|".join(self.missing_fields),
            "warnings": "|".join(self.warnings),
            "pressure_hpa": _csv_number(self.pressure_hpa),
            "temperature_c": _csv_number(self.temperature_c),
            "altitude_baro_m": _csv_number(self.altitude_baro_m),
            "altitude_fused_m": _csv_number(self.altitude_fused_m),
            "altitude_relative_m": _csv_number(self.altitude_relative_m),
            "accel_x_g": _csv_number(self.accel_x_g),
            "accel_y_g": _csv_number(self.accel_y_g),
            "accel_z_g": _csv_number(self.accel_z_g),
            "accel_magnitude_g": _csv_number(magnitude),
            "gyro_x_dps": _csv_number(self.gyro_x_dps),
            "gyro_y_dps": _csv_number(self.gyro_y_dps),
            "gyro_z_dps": _csv_number(self.gyro_z_dps),
            "quat_w": _csv_number(self.quaternion.w if self.quaternion else None),
            "quat_x": _csv_number(self.quaternion.x if self.quaternion else None),
            "quat_y": _csv_number(self.quaternion.y if self.quaternion else None),
            "quat_z": _csv_number(self.quaternion.z if self.quaternion else None),
            "roll_deg": _csv_number(roll),
            "pitch_deg": _csv_number(pitch),
            "yaw_deg": _csv_number(yaw),
            "rssi_dbm": _csv_number(self.rssi_dbm),
            "snr_db": _csv_number(self.snr_db),
            "flight_phase": self.flight_phase or "",
            "simulated": int(self.simulated),
        }


def _csv_number(value: float | None) -> str:
    return "" if value is None else f"{value:.6f}"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_required_int(data: Mapping[str, Any], name: str) -> int:
    if name not in data or data[name] is None:
        raise PacketValidationError(f"campo obrigatório ausente: {name}", "missing_field", name)
    value = data[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise PacketValidationError(
            f"campo '{name}' deve ser inteiro", "invalid_type", name
        )
    if value < 0:
        raise PacketValidationError(
            f"campo '{name}' não pode ser negativo", "out_of_range", name
        )
    return value


def _parse_optional_number(
    data: Mapping[str, Any],
    name: str,
    warnings: list[str],
) -> float | None:
    if name not in data or data[name] is None:
        return None
    value = data[name]
    if not _is_number(value):
        raise PacketValidationError(
            f"campo '{name}' deve ser numérico", "invalid_type", name
        )
    number = float(value)
    if not math.isfinite(number):
        raise PacketValidationError(
            f"campo '{name}' deve ser um número finito", "invalid_number", name
        )
    low, high = NUMERIC_LIMITS[name]
    if number < low or number > high:
        raise PacketValidationError(
            f"campo '{name}' fora da faixa plausível [{low}, {high}]",
            "out_of_range",
            name,
        )
    return number


def _parse_quaternion(data: Mapping[str, Any], warnings: list[str]) -> Quaternion | None:
    if "quaternion" not in data or data["quaternion"] is None:
        return None
    raw = data["quaternion"]
    if not isinstance(raw, Mapping):
        raise PacketValidationError(
            "campo 'quaternion' deve ser um objeto {w,x,y,z}",
            "invalid_quaternion",
            "quaternion",
        )
    components: list[float] = []
    for component in ("w", "x", "y", "z"):
        if component not in raw or raw[component] is None:
            raise PacketValidationError(
                f"quatérnion incompleto: componente '{component}' ausente",
                "invalid_quaternion",
                "quaternion",
            )
        value = raw[component]
        if not _is_number(value):
            raise PacketValidationError(
                f"componente '{component}' do quatérnion deve ser numérico",
                "invalid_quaternion",
                "quaternion",
            )
        number = float(value)
        if not math.isfinite(number):
            raise PacketValidationError(
                f"componente '{component}' do quatérnion não é finito",
                "invalid_quaternion",
                "quaternion",
            )
        components.append(number)

    quaternion = Quaternion(*components)
    norm = quaternion.norm
    if norm < 1e-6:
        raise PacketValidationError(
            "quatérnion com norma nula", "invalid_quaternion", "quaternion"
        )
    if abs(norm - 1.0) > 0.25:
        warnings.append(f"quatérnion normalizado (norma original {norm:.4f})")
    return quaternion.normalized()


def parse_mapping(
    data: Mapping[str, Any],
    *,
    simulated: bool = False,
    flight_phase: str | None = None,
) -> TelemetryPacket:
    """Valida um dicionário já decodificado e retorna um pacote normalizado."""

    if not isinstance(data, Mapping):
        raise PacketValidationError(
            "o pacote deve ser um objeto JSON", "not_an_object"
        )

    packet_id = _parse_required_int(data, "packet_id")
    timestamp_ms = _parse_required_int(data, "timestamp_ms")

    missing_required = [name for name in REQUIRED_SENSOR_FIELDS if name not in data or data[name] is None]
    if missing_required:
        raise PacketValidationError(
            "campos de sensores obrigatórios ausentes: " + ", ".join(missing_required),
            "missing_field",
            missing_required[0],
        )

    warnings: list[str] = []
    values: dict[str, float | None] = {}
    for name in ALL_SENSOR_FIELDS + LINK_FIELDS:
        values[name] = _parse_optional_number(data, name, warnings)

    # Campos obrigatórios de sensor já foram verificados acima, mas a checagem
    # de tipo/faixa também precisa ser aplicada a eles.
    for name in REQUIRED_SENSOR_FIELDS:
        if values[name] is None:
            raise PacketValidationError(
                f"campo de sensor obrigatório inválido: {name}", "invalid_type", name
            )

    quaternion = _parse_quaternion(data, warnings)
    missing_optional = tuple(
        name for name in OPTIONAL_FIELDS if values.get(name) is None
    )
    if quaternion is None:
        missing_optional = missing_optional + ("quaternion",)

    status = "partial" if missing_optional else "ok"

    return TelemetryPacket(
        packet_id=packet_id,
        timestamp_ms=timestamp_ms,
        pressure_hpa=values["pressure_hpa"],
        temperature_c=values["temperature_c"],
        altitude_baro_m=values["altitude_baro_m"],
        altitude_fused_m=values["altitude_fused_m"],
        accel_x_g=values["accel_x_g"],
        accel_y_g=values["accel_y_g"],
        accel_z_g=values["accel_z_g"],
        gyro_x_dps=values["gyro_x_dps"],
        gyro_y_dps=values["gyro_y_dps"],
        gyro_z_dps=values["gyro_z_dps"],
        quaternion=quaternion,
        rssi_dbm=values["rssi_dbm"],
        snr_db=values["snr_db"],
        simulated=simulated,
        flight_phase=flight_phase,
        validation_status=status,
        missing_fields=missing_optional,
        warnings=tuple(warnings),
    )


def parse_dl_text(
    text: str,
    *,
    simulated: bool = False,
    flight_phase: str | None = None,
) -> TelemetryPacket:
    """Converte o quadro '$DL,...*HH' (firmware ESP-NOW) em TelemetryPacket.

    Ordem dos 16 campos após "DL":
        pid, t_ms, press_Pa, temp_C, altBaro_m, altKalman_m,
        ax, ay, az (m/s²), gx, gy, gz (rad/s), qw, qx, qy, qz
    """

    text = text.strip()
    star = text.rfind("*")
    if not text.startswith("$DL,") or star < 0 or len(text) - star != 3:
        raise PacketValidationError(
            "quadro $DL malformado (cabeçalho ou *HH)", "malformed_frame"
        )

    body = text[1:star]
    try:
        expected = int(text[star + 1:], 16)
    except ValueError:
        raise PacketValidationError("checksum não hexadecimal", "bad_checksum")

    calc = 0
    for ch in body.encode("ascii", errors="replace"):
        calc ^= ch
    if calc != expected:
        raise PacketValidationError(
            f"checksum difere (calc {calc:02X}, recebido {expected:02X})",
            "bad_checksum",
        )

    parts = body.split(",")[1:]  # descarta "DL"
    if len(parts) != 16:
        raise PacketValidationError(
            f"esperados 16 campos, recebidos {len(parts)}", "bad_field_count"
        )

    try:
        packet_id = int(parts[0])
        timestamp_ms = int(parts[1])
        v = [float(p) for p in parts[2:]]
    except ValueError as exc:
        raise PacketValidationError(f"campo não numérico: {exc}", "invalid_type")

    (press_pa, temp_c, alt_baro, alt_fused,
     ax, ay, az, gx, gy, gz, qw, qx, qy, qz) = v

    g = GRAVITY_STANDARD_MPS2

    # Firmware: mundo z-para-cima, corpo = eixos do sensor.
    # Rotação de 180° em torno de X leva para NED/FRD: (w, x, -y, -z).
    # Premissa: o eixo X do sensor aponta para a frente. Ajuste conforme a montagem.
    data = {
        "packet_id": packet_id,
        "timestamp_ms": timestamp_ms,
        "pressure_hpa": press_pa / 100.0,
        "temperature_c": temp_c,
        "altitude_baro_m": alt_baro,
        "altitude_fused_m": alt_fused,
        "accel_x_g": ax / g,
        "accel_y_g": ay / g,
        "accel_z_g": az / g,
        "gyro_x_dps": gx * RAD2DEG,
        "gyro_y_dps": gy * RAD2DEG,
        "gyro_z_dps": gz * RAD2DEG,
        "quaternion": {"w": qw, "x": qx, "y": -qy, "z": -qz},
    }
    return parse_mapping(data, simulated=simulated, flight_phase=flight_phase)


def parse_line(
    line: str | bytes,
    *,
    max_bytes: int = DEFAULT_MAX_LINE_BYTES,
    simulated: bool = False,
    flight_phase: str | None = None,
) -> TelemetryPacket:
    """Valida uma linha recebida da serial (JSON ou quadro $DL, delimitado por newline)."""

    if isinstance(line, bytes):
        if len(line) > max_bytes:
            raise PacketValidationError(
                f"linha excede o limite de {max_bytes} bytes", "line_too_long"
            )
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PacketValidationError(
                f"linha não é UTF-8 válido: {exc}", "invalid_encoding"
            ) from exc
    elif isinstance(line, str):
        if len(line.encode("utf-8")) > max_bytes:
            raise PacketValidationError(
                f"linha excede o limite de {max_bytes} bytes", "line_too_long"
            )
        text = line
    else:
        raise PacketValidationError("tipo de linha inválido", "invalid_type")

    text = text.strip()
    if not text:
        raise PacketValidationError("linha vazia", "empty_line")

        # Quadro texto do firmware ESP-NOW ($DL,...*HH), mesmo com lixo antes/depois
    match = _DL_FRAME_RE.search(text)
    if match:
        return parse_dl_text(match.group(0), simulated=simulated, flight_phase=flight_phase)
    if text.startswith("$"):
        raise PacketValidationError(
            f"quadro $DL incompleto ou cortado: {text[:60]}", "partial_frame"
        )

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PacketValidationError(
            f"JSON malformado: {exc.msg} (linha {exc.lineno}, coluna {exc.colno})",
            "malformed_json",
        ) from exc

    return parse_mapping(data, simulated=simulated, flight_phase=flight_phase)