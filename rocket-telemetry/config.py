"""Configuração central da estação terrestre.

Todos os caminhos são resolvidos a partir do diretório deste arquivo, de modo
que ``python app.py`` funcione independentemente do diretório corrente. As
opções podem ser sobrescritas por variáveis de ambiente (prefixo ``ROCKET_``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
APP_VERSION = "1.0.0"
PROTOCOL_VERSION = "1.0"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5000


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    return value.strip() if value is not None and value.strip() else default


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _env_optional_float(name: str) -> float | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return None
    try:
        return float(value)
    except ValueError:
        return None


@dataclass
class Settings:
    """Configuração efetiva da aplicação."""

    # Servidor
    host: str = field(default_factory=lambda: _env_str("ROCKET_HOST", DEFAULT_HOST))
    port: int = field(default_factory=lambda: _env_int("ROCKET_PORT", DEFAULT_PORT))
    secret_key: str = field(
        default_factory=lambda: _env_str("ROCKET_SECRET_KEY", "rocket-telemetry-local")
    )
    log_level: str = field(default_factory=lambda: _env_str("ROCKET_LOG_LEVEL", "INFO"))

    # Diretórios de execução
    data_dir: Path = field(default_factory=lambda: Path(_env_str("ROCKET_DATA_DIR", str(BASE_DIR / "data"))))
    log_dir: Path = field(default_factory=lambda: Path(_env_str("ROCKET_LOG_DIR", str(BASE_DIR / "logs"))))

    # Serial
    serial_port: str = field(default_factory=lambda: _env_str("ROCKET_SERIAL_PORT", "COM3"))
    serial_baudrate: int = field(default_factory=lambda: _env_int("ROCKET_SERIAL_BAUD", 115200))
    serial_timeout_s: float = field(default_factory=lambda: _env_float("ROCKET_SERIAL_TIMEOUT", 1.0))
    serial_max_line_bytes: int = field(
        default_factory=lambda: _env_int("ROCKET_SERIAL_MAX_LINE_BYTES", 4096)
    )
    serial_reconnect_initial_s: float = field(
        default_factory=lambda: _env_float("ROCKET_SERIAL_RECONNECT_INITIAL", 2.0)
    )
    serial_reconnect_max_s: float = field(
        default_factory=lambda: _env_float("ROCKET_SERIAL_RECONNECT_MAX", 15.0)
    )

    # Simulador (valores padrão; a UI pode sobrescrever por sessão)
    sim_rate_hz: float = field(default_factory=lambda: _env_float("ROCKET_SIM_RATE_HZ", 20.0))
    sim_duration_s: float = field(default_factory=lambda: _env_float("ROCKET_SIM_DURATION_S", 180.0))
    sim_apogee_m: float = field(default_factory=lambda: _env_float("ROCKET_SIM_APOGEE_M", 1000.0))
    sim_noise: float = field(default_factory=lambda: _env_float("ROCKET_SIM_NOISE", 1.0))
    sim_loss_probability: float = field(
        default_factory=lambda: _env_float("ROCKET_SIM_LOSS_PROBABILITY", 0.0)
    )
    sim_seed: int | None = field(default_factory=lambda: _env_int("ROCKET_SIM_SEED", 0) or None)

    # Processamento / retenção
    history_size: int = field(default_factory=lambda: _env_int("ROCKET_HISTORY_SIZE", 5000))
    snapshot_points: int = field(default_factory=lambda: _env_int("ROCKET_SNAPSHOT_POINTS", 1500))
    rate_window_s: float = field(default_factory=lambda: _env_float("ROCKET_RATE_WINDOW_S", 5.0))
    stale_after_s: float = field(default_factory=lambda: _env_float("ROCKET_STALE_AFTER_S", 3.0))
    recorder_flush_interval_s: float = field(
        default_factory=lambda: _env_float("ROCKET_RECORDER_FLUSH_S", 1.0)
    )
    launch_reference_altitude_m: float | None = field(
        default_factory=lambda: _env_optional_float("ROCKET_LAUNCH_REFERENCE_ALTITUDE_M")
    )

    @classmethod
    def from_env(cls) -> "Settings":
        """Cria a configuração lendo as variáveis de ambiente ``ROCKET_*``."""

        return cls()

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

    @property
    def allowed_origins(self) -> list[str]:
        """Origens locais autorizadas para o handshake Socket.IO."""

        return [
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        ]

    def public_dict(self) -> dict:
        """Configuração segura para expor ao navegador."""

        return {
            "version": APP_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            "stale_after_s": self.stale_after_s,
            "render_hz": 10,
            "serial_port": self.serial_port,
            "serial_baudrate": self.serial_baudrate,
            "simulator_defaults": {
                "rate_hz": self.sim_rate_hz,
                "duration_s": self.sim_duration_s,
                "apogee_m": self.sim_apogee_m,
                "noise": self.sim_noise,
                "loss_probability": self.sim_loss_probability,
                "seed": self.sim_seed,
            },
        }
