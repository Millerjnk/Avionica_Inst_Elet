"""Leitura contínua da porta serial com reconexão controlada.

A thread de leitura nunca derruba o servidor Flask: falhas são convertidas em
eventos de estado/erro. O aplicativo inicia normalmente sem ESP32 conectado.

Formato esperado: JSON por linha (UTF-8, delimitado por ``\\n``). Linhas
maiores que ``max_line_bytes`` são descartadas com registro explícito, e o
buffer é limpo até a próxima quebra de linha para evitar que lixo contamine a
telemetria seguinte.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

try:  # pragma: no cover - import real exercitado na integração
    import serial  # type: ignore
    from serial.tools import list_ports  # type: ignore
except ImportError:  # pragma: no cover
    serial = None  # type: ignore
    list_ports = None  # type: ignore

from .parser import PacketValidationError, TelemetryPacket, parse_line


class SerialReaderError(RuntimeError):
    """Configuração serial inválida."""


class SerialTelemetryReader:
    """Lê linhas JSON de uma porta serial em segundo plano."""

    def __init__(
        self,
        port: str,
        *,
        baudrate: int = 115200,
        timeout_s: float = 1.0,
        max_line_bytes: int = 4096,
        reconnect_initial_s: float = 2.0,
        reconnect_max_s: float = 15.0,
        on_packet: Callable[[TelemetryPacket], None],
        on_invalid: Callable[[bytes, str], None] | None = None,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        serial_factory: Callable[..., Any] | None = None,
        logger: logging.Logger | None = None,
    ):
        if not port:
            raise SerialReaderError("porta serial não configurada")
        self.port = port
        self.baudrate = int(baudrate)
        self.timeout_s = max(0.05, float(timeout_s))
        self.max_line_bytes = max(64, int(max_line_bytes))
        self.reconnect_initial_s = max(0.2, float(reconnect_initial_s))
        self.reconnect_max_s = max(self.reconnect_initial_s, float(reconnect_max_s))
        self.on_packet = on_packet
        self.on_invalid = on_invalid
        self.on_status = on_status
        self.logger = logger or logging.getLogger(__name__)

        self._serial_factory = serial_factory
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._serial = None
        self._serial_lock = threading.Lock()
        self._discarding_line = False
        self._last_error: str | None = None

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"serial-reader-{self.port}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._serial_lock:
            ser = self._serial
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def join(self, timeout: float | None = 3.0) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    @property
    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def last_error(self) -> str | None:
        return self._last_error

    # ------------------------------------------------------------------
    # Loop principal
    # ------------------------------------------------------------------
    def _run(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            try:
                ser = self._open()
            except Exception as exc:
                attempt += 1
                delay = min(
                    self.reconnect_max_s,
                    self.reconnect_initial_s * (2 ** min(attempt - 1, 6)),
                )
                self._last_error = str(exc)
                self.logger.warning(
                    "Falha ao abrir %s (tentativa %d): %s. Nova tentativa em %.1f s",
                    self.port,
                    attempt,
                    exc,
                    delay,
                )
                self._emit_status(
                    state="reconnecting",
                    message=f"Falha ao abrir {self.port}: {exc}",
                    attempt=attempt,
                    retry_in_s=round(delay, 1),
                    last_error=str(exc),
                )
                self._stop_event.wait(delay)
                continue

            attempt = 0
            self._last_error = None
            with self._serial_lock:
                self._serial = ser
            self.logger.info("Porta serial %s aberta (%d baud)", self.port, self.baudrate)
            self._emit_status(
                state="connected",
                message=f"Conectado a {self.port}",
                attempt=0,
            )
            try:
                self._read_loop(ser)
            except Exception as exc:  # desconexão inesperada
                self._last_error = str(exc)
                self.logger.warning("Leitura serial interrompida: %s", exc)
                if not self._stop_event.is_set():
                    self._emit_status(
                        state="reconnecting",
                        message=f"Conexão perdida: {exc}",
                        attempt=1,
                        retry_in_s=round(self.reconnect_initial_s, 1),
                        last_error=str(exc),
                    )
            finally:
                self._close_serial(ser)

            if not self._stop_event.is_set():
                self._stop_event.wait(self.reconnect_initial_s)

        self._emit_status(state="disconnected", message="Leitura serial encerrada")

    def _open(self):
        factory = self._serial_factory
        if factory is None:
            if serial is None:
                raise SerialReaderError("pyserial não está instalado")
            factory = serial.Serial
        return factory(
            port=self.port,
            baudrate=self.baudrate,
            timeout=self.timeout_s,
        )

    def _read_loop(self, ser) -> None:
        buffer = bytearray()
        self._discarding_line = False
        last_data = time.monotonic()
        incomplete_timeout = max(2.0, self.timeout_s * 2.0)

        while not self._stop_event.is_set():
            waiting = getattr(ser, "in_waiting", 1)
            chunk = ser.read(max(1, int(waiting or 1)))
            if not chunk:
                if buffer and (time.monotonic() - last_data) >= incomplete_timeout:
                    raw = bytes(buffer)
                    buffer.clear()
                    self._reject(raw, "linha incompleta descartada após timeout")
                continue

            last_data = time.monotonic()
            chunk = bytes(chunk)

            if self._discarding_line:
                newline = chunk.find(b"\n")
                if newline < 0:
                    continue
                chunk = chunk[newline + 1 :]
                self._discarding_line = False

            buffer.extend(chunk)
            self._consume_lines(buffer)

            if len(buffer) > self.max_line_bytes:
                raw = bytes(buffer[: self.max_line_bytes])
                buffer.clear()
                self._discarding_line = True
                self._reject(
                    raw,
                    f"linha excede o limite de {self.max_line_bytes} bytes; descartada",
                )

    def _consume_lines(self, buffer: bytearray) -> None:
        while True:
            newline = buffer.find(b"\n")
            if newline < 0:
                return
            raw = bytes(buffer[:newline])
            del buffer[: newline + 1]
            raw = raw.rstrip(b"\r")
            if not raw.strip():
                continue
            if len(raw) > self.max_line_bytes:
                self._reject(
                    raw[: self.max_line_bytes],
                    f"linha excede o limite de {self.max_line_bytes} bytes",
                )
                continue
            try:
                packet = parse_line(raw, max_bytes=self.max_line_bytes)
            except PacketValidationError as exc:
                self._reject(raw, f"{exc.code}: {exc.message}")
                continue
            except Exception as exc:  # nunca deixar a thread morrer por um pacote
                self._reject(raw, f"erro inesperado ao interpretar pacote: {exc}")
                continue

            try:
                self.on_packet(packet)
            except Exception:
                self.logger.exception("Erro no consumidor de pacotes seriais")

    def _reject(self, raw: bytes, reason: str) -> None:
        self._last_error = reason
        self.logger.warning("Pacote serial rejeitado: %s", reason)
        if self.on_invalid is not None:
            try:
                self.on_invalid(raw, reason)
            except Exception:
                self.logger.exception("Erro no callback de pacote inválido")

    def _emit_status(self, **fields: Any) -> None:
        if self.on_status is None:
            return
        payload = {
            "port": self.port,
            "baudrate": self.baudrate,
            **fields,
        }
        try:
            self.on_status(payload)
        except Exception:
            self.logger.exception("Erro no callback de status serial")

    def _close_serial(self, ser) -> None:
        with self._serial_lock:
            if self._serial is ser:
                self._serial = None
        try:
            ser.close()
        except Exception:
            pass


def list_serial_ports() -> list[dict[str, str]]:
    """Lista portas COM disponíveis (Windows) ou equivalentes."""

    if list_ports is None:
        return []
    ports: list[dict[str, str]] = []
    try:
        for info in list_ports.comports():
            ports.append(
                {
                    "device": info.device,
                    "description": info.description or "",
                    "hwid": info.hwid or "",
                }
            )
    except Exception:
        return []
    return sorted(ports, key=lambda item: item["device"])
