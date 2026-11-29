"""Estado compartilhado e thread-safe da sessão de telemetria."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .parser import TelemetryPacket


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class SequenceOutcome:
    kind: str  # accepted | reset | duplicate | out_of_order
    gap: int = 0
    detail: str = ""


class SequenceTracker:
    """Detecta duplicatas, reordenação e lacunas de ``packet_id``.

    Uma queda brusca do identificador (por exemplo, reboot do ESP32) é tratada
    como reinício de sequência, não como um pacote atrasado eterno. O limiar
    evita confundir pequenas reordenações com reboot.
    """

    def __init__(self, duplicate_window: int = 512, reset_threshold: int = 1000):
        self._duplicate_window = max(16, int(duplicate_window))
        self._reset_threshold = max(1, int(reset_threshold))
        self._recent: deque[int] = deque()
        self._recent_set: set[int] = set()
        self._last_id: int | None = None

    def observe(self, packet_id: int) -> SequenceOutcome:
        if self._last_id is None:
            self._remember(packet_id)
            self._last_id = packet_id
            return SequenceOutcome("accepted")

        if packet_id == self._last_id or packet_id in self._recent_set:
            return SequenceOutcome("duplicate", detail="packet_id já recebido")

        if packet_id < self._last_id:
            if (self._last_id - packet_id) >= self._reset_threshold:
                self._recent.clear()
                self._recent_set.clear()
                self._remember(packet_id)
                self._last_id = packet_id
                return SequenceOutcome(
                    "reset",
                    detail="salto regressivo grande: possível reinício do firmware",
                )
            return SequenceOutcome(
                "out_of_order",
                detail=f"packet_id {packet_id} < último {self._last_id}",
            )

        gap = packet_id - self._last_id - 1
        self._last_id = packet_id
        self._remember(packet_id)
        return SequenceOutcome("accepted", gap=gap)

    def _remember(self, packet_id: int) -> None:
        self._recent.append(packet_id)
        self._recent_set.add(packet_id)
        while len(self._recent) > self._duplicate_window:
            old = self._recent.popleft()
            self._recent_set.discard(old)


class TelemetryState:
    """Estado da sessão corrente, histórico limitado e estatísticas.

    Todo acesso é protegido por um ``RLock``. Os métodos retornam cópias (ou
    estruturas recém-criadas) para que a serialização Socket.IO não leia dados
    mutáveis sem sincronização.
    """

    def __init__(
        self,
        *,
        history_size: int = 5000,
        rate_window_s: float = 5.0,
        snapshot_points: int = 1500,
        fixed_reference_altitude_m: float | None = None,
    ):
        self._lock = threading.RLock()
        self._history: deque[dict[str, Any]] = deque(maxlen=max(100, int(history_size)))
        self._snapshot_points = max(2, int(snapshot_points))
        self._rate_window_s = max(0.5, float(rate_window_s))
        self._fixed_reference = fixed_reference_altitude_m

        self._session_id: str | None = None
        self._mode: str | None = None
        self._active = False
        self._started_at: str | None = None
        self._started_mono = 0.0
        self._stopped_at: str | None = None
        self._stopped_mono = 0.0
        self._stopped_reason: str | None = None

        self._latest: dict[str, Any] | None = None
        self._tracker = SequenceTracker()
        self._rate_times: deque[float] = deque()

        self._reference_altitude_m = fixed_reference_altitude_m
        self._reference_is_auto = fixed_reference_altitude_m is None

        self._packets_received = 0
        self._packets_accepted = 0
        self._packets_duplicate = 0
        self._packets_out_of_order = 0
        self._packets_invalid = 0
        self._packets_lost = 0
        self._sequence_resets = 0
        self._recording_errors = 0

        self._max_altitude_m: float | None = None
        self._max_altitude_relative_m: float | None = None
        self._last_packet_mono: float | None = None
        self._last_packet_at: str | None = None
        self._last_packet_device_ms: int | None = None

        self._connections: dict[str, dict[str, Any]] = {
            "serial": {
                "source": "serial",
                "state": "disconnected",
                "message": "Nenhuma sessão serial ativa",
                "updated_at": utc_now_iso(),
            },
            "simulator": {
                "source": "simulator",
                "state": "idle",
                "message": "Simulador inativo",
                "updated_at": utc_now_iso(),
            },
        }

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------
    def begin_session(self, session_id: str, mode: str, *, now_mono: float | None = None) -> None:
        with self._lock:
            now = time.monotonic() if now_mono is None else now_mono
            self._session_id = session_id
            self._mode = mode
            self._active = True
            self._started_at = utc_now_iso()
            self._started_mono = now
            self._stopped_at = None
            self._stopped_mono = 0.0
            self._stopped_reason = None

            self._latest = None
            self._history.clear()
            self._tracker = SequenceTracker()
            self._rate_times.clear()

            self._reference_altitude_m = self._fixed_reference
            self._reference_is_auto = self._fixed_reference is None

            self._packets_received = 0
            self._packets_accepted = 0
            self._packets_duplicate = 0
            self._packets_out_of_order = 0
            self._packets_invalid = 0
            self._packets_lost = 0
            self._sequence_resets = 0
            self._recording_errors = 0

            self._max_altitude_m = None
            self._max_altitude_relative_m = None
            self._last_packet_mono = None
            self._last_packet_at = None
            self._last_packet_device_ms = None

            self._connections = {
                "serial": {
                    "source": "serial",
                    "state": "disconnected",
                    "message": "Sessão serial não iniciada",
                    "updated_at": utc_now_iso(),
                },
                "simulator": {
                    "source": "simulator",
                    "state": "idle",
                    "message": "Simulador inativo",
                    "updated_at": utc_now_iso(),
                },
            }

    def mark_stopped(self, reason: str, *, now_mono: float | None = None) -> None:
        with self._lock:
            if not self._active:
                self._stopped_reason = reason
                return
            self._active = False
            self._stopped_at = utc_now_iso()
            self._stopped_mono = time.monotonic() if now_mono is None else now_mono
            self._stopped_reason = reason

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def session_id(self) -> str | None:
        with self._lock:
            return self._session_id

    @property
    def mode(self) -> str | None:
        with self._lock:
            return self._mode

    @property
    def reference_altitude_m(self) -> float | None:
        with self._lock:
            return self._reference_altitude_m

    # ------------------------------------------------------------------
    # Ingestão
    # ------------------------------------------------------------------
    def process_packet(self, packet: TelemetryPacket) -> tuple[SequenceOutcome, dict[str, Any]]:
        """Aplica sequência/estatísticas e devolve o pacote serializável.

        Pacotes duplicados ou fora de ordem NÃO atualizam o valor "atual" nem o
        histórico do gráfico, mas são devolvidos para registro em CSV.
        """

        with self._lock:
            now_mono = time.monotonic()
            now_iso = utc_now_iso()
            packet.received_at = now_iso
            packet.received_at_ms = int(time.time() * 1000)
            packet.elapsed_s = max(0.0, now_mono - self._started_mono) if self._active else 0.0

            outcome = self._tracker.observe(packet.packet_id)
            self._packets_received += 1

            if outcome.kind == "duplicate":
                self._packets_duplicate += 1
                packet.validation_status = "duplicate"
                packet.altitude_relative_m = self._relative_altitude(packet)
                return outcome, packet.to_wire()

            if outcome.kind == "out_of_order":
                self._packets_out_of_order += 1
                packet.validation_status = "out_of_order"
                packet.altitude_relative_m = self._relative_altitude(packet)
                return outcome, packet.to_wire()

            if outcome.kind == "reset":
                self._sequence_resets += 1
                packet.warnings = packet.warnings + (outcome.detail,)

            self._packets_accepted += 1
            self._packets_lost += outcome.gap
            self._update_auto_reference(packet)
            packet.altitude_relative_m = self._relative_altitude(packet)

            wire = packet.to_wire()
            self._latest = wire
            self._history.append(wire)
            self._last_packet_mono = now_mono
            self._last_packet_at = now_iso
            self._last_packet_device_ms = packet.timestamp_ms

            self._rate_times.append(now_mono)
            self._purge_rate_times(now_mono)

            self._update_max_altitudes(wire)
            return outcome, wire

    def register_invalid(self) -> None:
        with self._lock:
            self._packets_invalid += 1

    def note_recording_error(self) -> None:
        with self._lock:
            self._recording_errors += 1

    def _update_auto_reference(self, packet: TelemetryPacket) -> None:
        if not self._reference_is_auto or self._reference_altitude_m is not None:
            return
        reference = packet.altitude_baro_m
        if reference is None:
            reference = packet.altitude_fused_m
        if reference is not None:
            self._reference_altitude_m = reference

    def _relative_altitude(self, packet: TelemetryPacket) -> float | None:
        if self._reference_altitude_m is None:
            return None
        altitude = packet.altitude_fused_m
        if altitude is None:
            altitude = packet.altitude_baro_m
        if altitude is None:
            return None
        return altitude - self._reference_altitude_m

    def _update_max_altitudes(self, wire: dict[str, Any]) -> None:
        absolute_candidates = [
            value
            for value in (wire.get("altitude_fused_m"), wire.get("altitude_baro_m"))
            if isinstance(value, (int, float))
        ]
        if absolute_candidates:
            value = float(max(absolute_candidates))
            self._max_altitude_m = value if self._max_altitude_m is None else max(self._max_altitude_m, value)

        relative = wire.get("altitude_relative_m")
        if isinstance(relative, (int, float)):
            self._max_altitude_relative_m = (
                float(relative)
                if self._max_altitude_relative_m is None
                else max(self._max_altitude_relative_m, float(relative))
            )

    def _purge_rate_times(self, now_mono: float) -> None:
        cutoff = now_mono - self._rate_window_s
        while self._rate_times and self._rate_times[0] < cutoff:
            self._rate_times.popleft()

    # ------------------------------------------------------------------
    # Conexões
    # ------------------------------------------------------------------
    def update_connection(self, source: str, **fields: Any) -> dict[str, Any]:
        if source not in ("serial", "simulator"):
            raise ValueError(f"fonte de conexão desconhecida: {source}")
        with self._lock:
            current = dict(self._connections[source])
            current.update(fields)
            current["source"] = source
            current["updated_at"] = utc_now_iso()
            self._connections[source] = current
            return dict(current)

    # ------------------------------------------------------------------
    # Consultas
    # ------------------------------------------------------------------
    def session_status(self) -> dict[str, Any]:
        with self._lock:
            if self._active:
                duration = time.monotonic() - self._started_mono
            elif self._started_mono:
                duration = max(0.0, self._stopped_mono - self._started_mono)
            else:
                duration = 0.0
            return {
                "active": self._active,
                "session_id": self._session_id,
                "mode": self._mode,
                "started_at": self._started_at,
                "stopped_at": self._stopped_at,
                "stopped_reason": self._stopped_reason,
                "duration_s": round(duration, 2),
                "reference_altitude_m": self._reference_altitude_m,
                "reference_is_auto": self._reference_is_auto,
                "connections": {
                    "serial": dict(self._connections["serial"]),
                    "simulator": dict(self._connections["simulator"]),
                },
            }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            self._purge_rate_times(now)
            if self._active and self._started_mono:
                elapsed = max(0.0, now - self._started_mono)
                denominator = min(self._rate_window_s, max(0.5, elapsed))
                rate = len(self._rate_times) / denominator
                last_age = (now - self._last_packet_mono) if self._last_packet_mono else None
            else:
                rate = 0.0
                last_age = None

            total_expected = self._packets_accepted + self._packets_lost
            loss_rate = (self._packets_lost / total_expected) if total_expected else 0.0

            return {
                "packets_received": self._packets_received,
                "packets_accepted": self._packets_accepted,
                "packets_invalid": self._packets_invalid,
                "packets_duplicate": self._packets_duplicate,
                "packets_out_of_order": self._packets_out_of_order,
                "packets_lost_estimate": self._packets_lost,
                "packets_loss_rate": round(loss_rate, 6),
                "sequence_resets": self._sequence_resets,
                "recording_errors": self._recording_errors,
                "rate_hz": round(rate, 2),
                "last_packet_age_s": None if last_age is None else round(last_age, 3),
                "last_packet_at": self._last_packet_at,
                "last_packet_device_ms": self._last_packet_device_ms,
                "max_altitude_m": self._max_altitude_m,
                "max_altitude_relative_m": self._max_altitude_relative_m,
                "reference_altitude_m": self._reference_altitude_m,
                "session_elapsed_s": round(elapsed, 2) if self._active else 0.0,
            }

    def latest(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._latest) if self._latest else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            history = list(self._history)
            if len(history) > self._snapshot_points:
                step = math.ceil(len(history) / self._snapshot_points)
                history = history[::step]
                if self._history and history[-1] is not self._history[-1]:
                    history.append(self._history[-1])
            return {
                "session": self.session_status(),
                "stats": self.stats(),
                "latest": dict(self._latest) if self._latest else None,
                "history": history,
                "connections": {
                    "serial": dict(self._connections["serial"]),
                    "simulator": dict(self._connections["simulator"]),
                },
                "server_time": utc_now_iso(),
            }

    def reset(self) -> None:
        """Limpa o estado (usado por testes e pelo desligamento)."""

        with self._lock:
            self._active = False
            self._session_id = None
            self._mode = None
            self._started_at = None
            self._started_mono = 0.0
            self._stopped_at = None
            self._stopped_mono = 0.0
            self._stopped_reason = None
            self._latest = None
            self._history.clear()
            self._rate_times.clear()
            self._tracker = SequenceTracker()
            self._packets_received = 0
            self._packets_accepted = 0
            self._packets_duplicate = 0
            self._packets_out_of_order = 0
            self._packets_invalid = 0
            self._packets_lost = 0
            self._sequence_resets = 0
            self._recording_errors = 0
            self._max_altitude_m = None
            self._max_altitude_relative_m = None
            self._last_packet_mono = None
            self._last_packet_at = None
            self._last_packet_device_ms = None
