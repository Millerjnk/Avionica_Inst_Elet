"""Orquestração da aquisição, validação, registro e distribuição Socket.IO.

Há uma única rotina de aquisição por sessão, independentemente do número de
navegadores conectados. A renderização no frontend é desacoplada: o backend
emite cada pacote aceito e o navegador decide a cadência de desenho.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Callable

from config import Settings

from .parser import PacketValidationError, TelemetryPacket, parse_mapping
from .recorder import CsvRecorder, RecorderError
from .serial_reader import SerialTelemetryReader
from .simulator import PHASE_LABELS, FlightSimulator, SimulatedSample, SimulatorConfig
from .state import TelemetryState, utc_now_iso


class SessionError(RuntimeError):
    def __init__(self, message: str, code: str = "session_error"):
        super().__init__(message)
        self.message = message
        self.code = code


class TelemetryProcessor:
    """Coordena simulador/serial, estado, CSV e eventos Socket.IO."""

    def __init__(
        self,
        settings: Settings,
        state: TelemetryState,
        emit: Callable[[str, dict[str, Any]], None],
        *,
        logger: logging.Logger | None = None,
        serial_factory: Callable[..., Any] | None = None,
        simulator_factory: Callable[[SimulatorConfig], FlightSimulator] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.state = state
        self.emit = emit
        self.logger = logger or logging.getLogger(__name__)
        self._serial_factory = serial_factory
        self._simulator_factory = simulator_factory or FlightSimulator
        self._clock = clock

        self._operation_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._error_lock = threading.Lock()
        self._finalizing = False

        self._stop_event = threading.Event()
        self._sim_thread: threading.Thread | None = None
        self._serial_reader: SerialTelemetryReader | None = None
        self._recorder: CsvRecorder | None = None
        self._session_mode: str | None = None
        self._last_error_emit: dict[str, float] = {}
        self._suppressed_errors: dict[str, int] = {}
        self._last_sim_phase: str | None = None

    # ------------------------------------------------------------------
    # API de sessão
    # ------------------------------------------------------------------
    def start_session(self, mode: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._operation_lock:
            return self._start_session_internal(mode, options or {})

    def stop_session(self, reason: str = "user") -> dict[str, Any]:
        with self._operation_lock:
            return self._finalize(reason)

    def restart_simulation(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._operation_lock:
            self._finalize("restart")
            return self._start_session_internal("simulation", options or {})

    @property
    def current_recording(self) -> dict[str, Any] | None:
        """Informações públicas do arquivo CSV da sessão corrente, se houver."""

        recorder = self._get_recorder()
        if recorder is None:
            return None
        return {
            "file": recorder.path.name,
            "rows": recorder.rows_written,
            "rejected_rows": recorder.rejected_rows,
        }

    def flush_recording(self) -> None:
        """Garante que o CSV esteja legível por outro processo (exportação)."""

        recorder = self._get_recorder()
        if recorder is None:
            return
        try:
            recorder.flush()
        except RecorderError as exc:
            self._note_recording_failure(exc)

    def shutdown(self) -> None:
        try:
            with self._operation_lock:
                if self.state.active or self._get_recorder() is not None:
                    self._finalize("server_shutdown", force=True)
        except Exception:
            self.logger.exception("Falha ao encerrar a sessão durante o shutdown")

    def _start_session_internal(self, mode: str, options: dict[str, Any]) -> dict[str, Any]:
        mode = str(mode or "").strip().lower()
        if mode not in ("simulation", "real"):
            raise SessionError(
                "modo inválido: use 'simulation' ou 'real'", "invalid_mode"
            )
        if self.state.active:
            raise SessionError(
                "já existe uma sessão ativa; encerre-a antes de iniciar outra",
                "session_active",
            )

        session_id = self._new_session_id(mode)

        # Constrói e valida tudo antes de criar arquivos/estado.
        simulator: FlightSimulator | None = None
        serial_reader: SerialTelemetryReader | None = None
        if mode == "simulation":
            sim_config = self._build_simulator_config(options)
            try:
                simulator = self._simulator_factory(sim_config)
            except Exception as exc:
                raise SessionError(f"falha ao criar simulador: {exc}", "simulator_error") from exc
        else:
            port, baudrate = self._serial_options(options)
            try:
                serial_reader = self._make_serial_reader(port, baudrate)
            except Exception as exc:
                raise SessionError(f"configuração serial inválida: {exc}", "serial_error") from exc

        recorder = CsvRecorder(
            self.settings.data_dir,
            session_id,
            mode,
            flush_interval_s=self.settings.recorder_flush_interval_s,
            logger=self.logger,
        )
        try:
            recorder.start()
        except RecorderError as exc:
            raise SessionError(f"não foi possível iniciar o registro: {exc}", "recorder_error") from exc

        self._session_mode = mode
        self._stop_event = threading.Event()
        self._finalizing = False
        self.state.begin_session(session_id, mode)

        with self._lifecycle_lock:
            self._recorder = recorder
            self._serial_reader = serial_reader
            self._last_sim_phase = None

        try:
            if mode == "simulation":
                assert simulator is not None
                self.state.update_connection(
                    "simulator",
                    state="starting",
                    message="Iniciando simulação de voo",
                    phase="PAD",
                    phase_label=PHASE_LABELS.get("PAD", "PAD"),
                    sample_rate_hz=simulator.config.sample_rate_hz,
                )
                thread = threading.Thread(
                    target=self._simulation_loop,
                    args=(simulator, self._stop_event),
                    name=f"simulator-{session_id}",
                    daemon=True,
                )
                with self._lifecycle_lock:
                    self._sim_thread = thread
                thread.start()
            else:
                assert serial_reader is not None
                self.state.update_connection(
                    "serial",
                    state="connecting",
                    message=f"Conectando a {serial_reader.port}",
                    port=serial_reader.port,
                    baudrate=serial_reader.baudrate,
                )
                serial_reader.start()
        except Exception as exc:
            self.logger.exception("Falha ao iniciar a aquisição")
            self._finalize("start_error", force=True)
            raise SessionError(f"falha ao iniciar aquisição: {exc}", "start_error") from exc

        self.logger.info("Sessão iniciada: %s (%s)", session_id, mode)
        status = self._status_payload(reason="session_started")
        self._emit("session_status", status)
        self._emit_connections()
        return status

    def _finalize(
        self,
        reason: str,
        *,
        force: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Encerra a sessão, fecha o CSV e publica o estado final."""

        current_thread = threading.current_thread()
        with self._lifecycle_lock:
            if self._finalizing:
                return self._status_payload(reason=reason)
            if not self.state.active and not force and self._recorder is None:
                return self._status_payload(reason=reason)
            self._finalizing = True
            self._stop_event.set()
            recorder = self._recorder
            self._recorder = None
            serial_reader = self._serial_reader
            self._serial_reader = None
            sim_thread = self._sim_thread
            if sim_thread is not current_thread:
                self._sim_thread = None

        if serial_reader is not None:
            try:
                serial_reader.stop()
                serial_reader.join(timeout=3.0)
            except Exception:
                self.logger.exception("Falha ao encerrar a leitura serial")

        if sim_thread is not None and sim_thread is not current_thread:
            sim_thread.join(timeout=3.0)
            if sim_thread.is_alive():
                self.logger.warning("Thread do simulador não encerrou em 3 s")

        recording_info: dict[str, Any] | None = None
        if recorder is not None:
            recording_info = {
                "file": recorder.path.name,
                "rows": recorder.rows_written,
                "rejected_rows": recorder.rejected_rows,
            }
            try:
                recorder.close()
            except Exception:
                self.logger.exception("Falha ao fechar o arquivo CSV")

        self.state.mark_stopped(reason)
        if self.state.mode == "simulation":
            self.state.update_connection(
                "simulator",
                state="error" if error else "idle",
                message=error or f"Simulação encerrada ({reason})",
            )
        else:
            self.state.update_connection(
                "serial",
                state="disconnected",
                message=f"Leitura serial encerrada ({reason})",
            )

        with self._lifecycle_lock:
            self._finalizing = False

        self.logger.info("Sessão encerrada: motivo=%s", reason)
        status = self._status_payload(reason=reason, recording=recording_info)
        self._emit("session_status", status)
        self._emit_connections()
        if error:
            self._emit_error(
                "acquisition_error", error, severity="critical", force=True, source=self._session_mode
            )
        return status

    # ------------------------------------------------------------------
    # Loop do simulador
    # ------------------------------------------------------------------
    def _simulation_loop(self, simulator: FlightSimulator, stop_event: threading.Event) -> None:
        period = 1.0 / simulator.config.sample_rate_hz
        next_deadline = self._clock()
        error_message: str | None = None
        try:
            while not stop_event.is_set():
                sample: SimulatedSample | None = simulator.step(period)
                if sample is not None:
                    self._record_sim_phase(sample.flight_phase)
                    try:
                        packet = parse_mapping(
                            sample.payload,
                            simulated=True,
                            flight_phase=sample.flight_phase,
                        )
                    except PacketValidationError as exc:
                        self.logger.error("Simulador gerou pacote inválido: %s", exc)
                        self._emit_error(
                            "simulator_validation_error",
                            f"Pacote simulado rejeitado: {exc.message}",
                            severity="critical",
                            source="simulation",
                        )
                    else:
                        packet.source = "simulation"
                        self.ingest_packet(packet, source="simulation")

                if simulator.finished:
                    break

                next_deadline += period
                delay = next_deadline - self._clock()
                if delay > 0:
                    stop_event.wait(delay)
                elif delay < -1.0:
                    # Recupera o relógio após uma pausa longa sem gerar rajada.
                    next_deadline = self._clock()
        except Exception as exc:  # nunca deixar a thread morrer silenciosamente
            error_message = f"erro interno no simulador: {exc}"
            self.logger.exception(error_message)
        finally:
            if not stop_event.is_set():
                self._finalize(
                    "simulation_complete" if error_message is None else "simulation_error",
                    error=error_message,
                )

    def _record_sim_phase(self, phase: str) -> None:
        if phase == self._last_sim_phase:
            return
        self._last_sim_phase = phase
        connection = self.state.update_connection(
            "simulator",
            state="running",
            message=PHASE_LABELS.get(phase, phase),
            phase=phase,
            phase_label=PHASE_LABELS.get(phase, phase),
        )
        self._emit("connection_status", connection)

    # ------------------------------------------------------------------
    # Ingestão
    # ------------------------------------------------------------------
    def ingest_packet(self, packet: TelemetryPacket, *, source: str) -> None:
        if not self.state.active:
            return
        packet.source = source
        outcome, wire = self.state.process_packet(packet)

        self._record_packet(packet)

        if outcome.kind in ("duplicate", "out_of_order"):
            self._emit_error(
                outcome.kind,
                outcome.detail or f"pacote {outcome.kind}",
                severity="warning",
                source=source,
                packet_id=packet.packet_id,
            )
            return

        stats = self.state.stats()
        self._emit(
            "telemetry_update",
            {
                "packet": wire,
                "stats": stats,
                "session_id": self.state.session_id,
                "mode": self.state.mode,
            },
        )

        if outcome.kind == "reset":
            self._emit_error(
                "sequence_reset",
                outcome.detail,
                severity="warning",
                source=source,
                packet_id=packet.packet_id,
            )
        elif outcome.gap > 0:
            self._emit_error(
                "packet_loss",
                f"{outcome.gap} pacote(s) não recebido(s) antes do packet_id {packet.packet_id}",
                severity="warning",
                source=source,
                packet_id=packet.packet_id,
                lost=outcome.gap,
            )

    def handle_invalid_line(self, raw: bytes | str, reason: str, *, source: str = "serial") -> None:
        if not self.state.active:
            return
        self.state.register_invalid()
        recorder = self._get_recorder()
        if recorder is not None:
            try:
                recorder.record_rejected(raw, reason, source)
            except RecorderError as exc:
                self._note_recording_failure(exc)
        self._emit_error(
            "invalid_packet",
            reason,
            severity="warning",
            source=source,
        )

    def handle_serial_status(self, payload: dict[str, Any]) -> None:
        connection = self.state.update_connection("serial", **payload)
        self._emit("connection_status", connection)

    def _record_packet(self, packet: TelemetryPacket) -> None:
        recorder = self._get_recorder()
        if recorder is None:
            return
        try:
            recorder.record(packet)
        except RecorderError as exc:
            self._note_recording_failure(exc)

    def _note_recording_failure(self, exc: Exception) -> None:
        self.state.note_recording_error()
        self.logger.error("Falha de gravação CSV: %s", exc)
        self._emit_error(
            "recording_error",
            f"falha ao gravar CSV: {exc}",
            severity="critical",
            force=True,
        )

    def _get_recorder(self) -> CsvRecorder | None:
        with self._lifecycle_lock:
            return self._recorder

    # ------------------------------------------------------------------
    # Serial
    # ------------------------------------------------------------------
    def _serial_options(self, options: dict[str, Any]) -> tuple[str, int]:
        port = str(options.get("port") or self.settings.serial_port or "").strip()
        if not port:
            raise SessionError(
                "selecione uma porta serial para o modo REAL", "serial_port_required"
            )
        try:
            baudrate = int(options.get("baudrate") or self.settings.serial_baudrate)
        except (TypeError, ValueError) as exc:
            raise SessionError("baudrate inválido", "invalid_options") from exc
        if not 1200 <= baudrate <= 921600:
            raise SessionError(
                "baudrate deve estar entre 1200 e 921600", "invalid_options"
            )
        return port, baudrate

    def _make_serial_reader(self, port: str, baudrate: int) -> SerialTelemetryReader:
        def on_packet(packet: TelemetryPacket) -> None:
            self.ingest_packet(packet, source="serial")

        def on_invalid(raw: bytes, reason: str) -> None:
            self.handle_invalid_line(raw, reason, source="serial")

        def on_status(payload: dict[str, Any]) -> None:
            self.handle_serial_status(payload)

        return SerialTelemetryReader(
            port,
            baudrate=baudrate,
            timeout_s=self.settings.serial_timeout_s,
            max_line_bytes=self.settings.serial_max_line_bytes,
            reconnect_initial_s=self.settings.serial_reconnect_initial_s,
            reconnect_max_s=self.settings.serial_reconnect_max_s,
            on_packet=on_packet,
            on_invalid=on_invalid,
            on_status=on_status,
            serial_factory=self._serial_factory,
            logger=self.logger,
        )

    # ------------------------------------------------------------------
    # Configuração do simulador
    # ------------------------------------------------------------------
    def _build_simulator_config(self, options: dict[str, Any]) -> SimulatorConfig:
        defaults = self.settings

        def number(name: str, default: float) -> float:
            if name not in options or options[name] in (None, ""):
                return default
            try:
                return float(options[name])
            except (TypeError, ValueError) as exc:
                raise SessionError(
                    f"parâmetro '{name}' deve ser numérico", "invalid_options"
                ) from exc

        seed_value: int | None = defaults.sim_seed
        if "seed" in options:
            raw_seed = options["seed"]
            if raw_seed in (None, ""):
                seed_value = None
            else:
                try:
                    seed_value = int(raw_seed)
                except (TypeError, ValueError) as exc:
                    raise SessionError(
                        "semente deve ser um número inteiro", "invalid_options"
                    ) from exc

        config = SimulatorConfig(
            sample_rate_hz=number("rate_hz", defaults.sim_rate_hz),
            duration_s=number("duration_s", defaults.sim_duration_s),
            target_apogee_m=number("apogee_m", defaults.sim_apogee_m),
            noise_scale=number("noise", defaults.sim_noise),
            packet_loss_probability=number("loss_probability", defaults.sim_loss_probability),
            seed=seed_value,
        )
        try:
            config.validate()
        except Exception as exc:
            raise SessionError(str(exc), "invalid_options") from exc
        return config

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------
    def _new_session_id(self, mode: str) -> str:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        suffix = "sim" if mode == "simulation" else "real"
        return f"{stamp}-{suffix}-{secrets.token_hex(2)}"

    def _status_payload(
        self,
        reason: str | None = None,
        recording: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self.state.session_status()
        payload["stats"] = self.state.stats()
        payload["reason"] = reason
        payload["recording"] = recording
        payload["server_time"] = utc_now_iso()
        return payload

    def _emit_connections(self) -> None:
        for source in ("serial", "simulator"):
            with self._lifecycle_lock:
                payload = self.state.session_status()["connections"][source]
            self._emit("connection_status", payload)

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        try:
            self.emit(event, payload)
        except Exception:
            self.logger.exception("Falha ao emitir evento %s", event)

    def _emit_error(
        self,
        code: str,
        message: str,
        *,
        severity: str = "warning",
        source: str | None = None,
        force: bool = False,
        **extra: Any,
    ) -> None:
        now = self._clock()
        with self._error_lock:
            last = self._last_error_emit.get(code)
            if not force and last is not None and (now - last) < 2.0:
                self._suppressed_errors[code] = self._suppressed_errors.get(code, 0) + 1
                return
            suppressed = self._suppressed_errors.pop(code, 0)
            self._last_error_emit[code] = now

        payload = {
            "code": code,
            "message": message,
            "severity": severity,
            "source": source,
            "session_id": self.state.session_id,
            "timestamp": utc_now_iso(),
            "suppressed_since_last": suppressed,
            **extra,
        }
        self.logger.log(
            logging.ERROR if severity == "critical" else logging.WARNING,
            "Telemetria [%s]: %s",
            code,
            message,
        )
        self._emit("telemetry_error", payload)

    def snapshot(self) -> dict[str, Any]:
        snapshot = self.state.snapshot()
        recording = self.current_recording
        if recording is not None:
            snapshot["recording"] = recording
        return snapshot
