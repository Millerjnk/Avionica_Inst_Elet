"""Gravação persistente de telemetria em CSV.

A gravação é síncrona em relação ao ingest, mas com buffer do sistema
operacional: nenhum dado é colocado em uma fila que possa ser descartada. Um
flush periódico limita a perda em caso de queda abrupta do processo. O arquivo
é fechado explicitamente ao final da sessão.
"""

from __future__ import annotations

import csv
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .parser import TelemetryPacket

CSV_FIELDNAMES = [
    "session_id",
    "mode",
    "source",
    "packet_id",
    "timestamp_ms",
    "received_at",
    "received_at_ms",
    "elapsed_s",
    "validation_status",
    "missing_fields",
    "warnings",
    "pressure_hpa",
    "temperature_c",
    "altitude_baro_m",
    "altitude_fused_m",
    "altitude_relative_m",
    "accel_x_g",
    "accel_y_g",
    "accel_z_g",
    "accel_magnitude_g",
    "gyro_x_dps",
    "gyro_y_dps",
    "gyro_z_dps",
    "quat_w",
    "quat_x",
    "quat_y",
    "quat_z",
    "roll_deg",
    "pitch_deg",
    "yaw_deg",
    "rssi_dbm",
    "snr_db",
    "flight_phase",
    "simulated",
]

REJECTED_FIELDNAMES = [
    "session_id",
    "mode",
    "source",
    "received_at",
    "received_at_ms",
    "reason",
    "raw",
]


class RecorderError(RuntimeError):
    """Falha ao criar ou escrever o arquivo de registro."""


def sanitize_session_id(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:120]


class CsvRecorder:
    """Um arquivo CSV independente por sessão."""

    def __init__(
        self,
        data_dir: Path | str,
        session_id: str,
        mode: str,
        *,
        flush_interval_s: float = 1.0,
        logger: logging.Logger | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.session_id = sanitize_session_id(session_id)
        self.mode = mode
        self.flush_interval_s = max(0.0, float(flush_interval_s))
        self.logger = logger or logging.getLogger(__name__)

        self._lock = threading.RLock()
        self._file = None
        self._writer: csv.DictWriter | None = None
        self._rejected_file = None
        self._rejected_writer: csv.DictWriter | None = None
        self._last_flush = 0.0
        self._rows_written = 0
        self._rejected_rows = 0
        self._closed = False
        self._error: str | None = None

    @property
    def path(self) -> Path:
        return self.data_dir / f"{self.session_id}.csv"

    @property
    def rejected_path(self) -> Path:
        return self.data_dir / f"{self.session_id}_rejected.csv"

    @property
    def rows_written(self) -> int:
        with self._lock:
            return self._rows_written

    @property
    def rejected_rows(self) -> int:
        with self._lock:
            return self._rejected_rows

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._error

    def start(self) -> Path:
        with self._lock:
            if self._file is not None:
                return self.path
            if self._closed:
                raise RecorderError("recorder já foi encerrado")
            try:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                self._file = open(self.path, "w", newline="", encoding="utf-8")
                self._writer = csv.DictWriter(
                    self._file,
                    fieldnames=CSV_FIELDNAMES,
                    lineterminator="\n",
                    extrasaction="ignore",
                )
                self._writer.writeheader()
                self._file.flush()

                self._rejected_file = open(self.rejected_path, "w", newline="", encoding="utf-8")
                self._rejected_writer = csv.DictWriter(
                    self._rejected_file,
                    fieldnames=REJECTED_FIELDNAMES,
                    lineterminator="\n",
                    extrasaction="ignore",
                )
                self._rejected_writer.writeheader()
                self._rejected_file.flush()
                self._last_flush = time.monotonic()
                self.logger.info("Registro CSV iniciado: %s", self.path)
            except OSError as exc:
                self._error = str(exc)
                self._close_files_quietly()
                raise RecorderError(f"não foi possível criar o CSV: {exc}") from exc
            return self.path

    def record(self, packet: TelemetryPacket) -> None:
        """Grava um pacote sintaticamente válido (mesmo duplicado/fora de ordem)."""

        with self._lock:
            self._ensure_open()
            assert self._writer is not None
            try:
                self._writer.writerow(packet.to_csv_row(self.session_id, self.mode))
                self._rows_written += 1
                self._maybe_flush()
            except OSError as exc:
                self._error = str(exc)
                raise RecorderError(f"falha ao gravar telemetria: {exc}") from exc

    def record_rejected(self, raw: str | bytes, reason: str, source: str) -> None:
        """Registra uma linha rejeitada para diagnóstico (nunca em silêncio)."""

        with self._lock:
            self._ensure_open()
            assert self._rejected_writer is not None
            if isinstance(raw, bytes):
                raw_text = raw.decode("utf-8", errors="replace")
            else:
                raw_text = str(raw)
            raw_text = raw_text.replace("\r", "\\r").replace("\n", "\\n")[:2048]
            row = {
                "session_id": self.session_id,
                "mode": self.mode,
                "source": source,
                "received_at": datetime.now(timezone.utc)
                .astimezone()
                .isoformat(timespec="milliseconds"),
                "received_at_ms": int(time.time() * 1000),
                "reason": reason[:500],
                "raw": raw_text,
            }
            try:
                self._rejected_writer.writerow(row)
                self._rejected_rows += 1
                self._maybe_flush()
            except OSError as exc:
                self._error = str(exc)
                raise RecorderError(f"falha ao gravar linha rejeitada: {exc}") from exc

    def flush(self) -> None:
        """Força o envio do buffer para o sistema operacional."""

        with self._lock:
            if self._closed:
                return
            for file_obj in (self._file, self._rejected_file):
                if file_obj is not None:
                    try:
                        file_obj.flush()
                    except OSError as exc:
                        self._error = str(exc)
                        raise RecorderError(f"falha ao descarregar CSV: {exc}") from exc
            self._last_flush = time.monotonic()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._file is not None:
                    self._file.flush()
                    try:
                        os.fsync(self._file.fileno())
                    except OSError:
                        pass
                if self._rejected_file is not None:
                    self._rejected_file.flush()
                    try:
                        os.fsync(self._rejected_file.fileno())
                    except OSError:
                        pass
                self.logger.info(
                    "Registro CSV encerrado: %s (%d linhas, %d rejeitadas)",
                    self.path,
                    self._rows_written,
                    self._rejected_rows,
                )
            finally:
                self._close_files_quietly()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RecorderError("recorder encerrado")
        if self._file is None or self._rejected_file is None:
            raise RecorderError("recorder não foi iniciado")

    def _maybe_flush(self) -> None:
        now = time.monotonic()
        if now - self._last_flush >= self.flush_interval_s:
            if self._file is not None:
                self._file.flush()
            if self._rejected_file is not None:
                self._rejected_file.flush()
            self._last_flush = now

    def _close_files_quietly(self) -> None:
        for file_obj in (self._rejected_file, self._file):
            if file_obj is not None:
                try:
                    file_obj.close()
                except OSError:
                    pass
        self._file = None
        self._rejected_file = None
        self._writer = None
        self._rejected_writer = None

    def __enter__(self) -> "CsvRecorder":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def list_recordings(data_dir: Path | str) -> list[dict[str, Any]]:
    """Lista arquivos CSV de sessão (exclui os de rejeição)."""

    root = Path(data_dir)
    if not root.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.name.endswith("_rejected.csv"):
            continue
        stat = path.stat()
        items.append(
            {
                "name": path.name,
                "path": str(path),
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    stat.st_mtime, timezone.utc
                ).astimezone().isoformat(timespec="seconds"),
            }
        )
    return items
