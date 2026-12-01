"""Ponto de entrada da estação terrestre de telemetria.

Execute com ``python app.py`` e abra ``http://127.0.0.1:5000``.
"""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_from_directory
from flask_socketio import SocketIO, emit

from config import APP_VERSION, PROTOCOL_VERSION, Settings
from telemetry.processor import SessionError, TelemetryProcessor
from telemetry.recorder import list_recordings
from telemetry.serial_reader import list_serial_ports
from telemetry.state import TelemetryState

SAFE_SESSION_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _configure_logging(settings: Settings) -> logging.Logger:
    logger = logging.getLogger("rocket")
    logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    logger.propagate = False
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)

    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            settings.log_dir / "ground_station.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError as exc:  # não impede a operação, mas fica visível
        logger.warning("Não foi possível abrir o arquivo de log: %s", exc)

    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    return logger


def create_app(
    settings: Settings | None = None,
    *,
    testing: bool = False,
) -> tuple[Flask, SocketIO, TelemetryProcessor]:
    settings = settings or Settings.from_env()
    settings.ensure_directories()
    logger = _configure_logging(settings)

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.secret_key,
        TESTING=testing,
        JSON_SORT_KEYS=False,
    )

    socketio = SocketIO(
        app,
        async_mode="threading",
        cors_allowed_origins=settings.allowed_origins,
        logger=False,
        engineio_logger=False,
    )

    state = TelemetryState(
        history_size=settings.history_size,
        rate_window_s=settings.rate_window_s,
        snapshot_points=settings.snapshot_points,
        fixed_reference_altitude_m=settings.launch_reference_altitude_m,
    )

    def broadcast(event: str, payload: dict[str, Any]) -> None:
        socketio.emit(event, payload)

    processor = TelemetryProcessor(
        settings=settings,
        state=state,
        emit=broadcast,
        logger=logger,
    )

    app.extensions["rocket_settings"] = settings
    app.extensions["telemetry_state"] = state
    app.extensions["telemetry_processor"] = processor
    app.extensions["socketio"] = socketio

    # ------------------------------------------------------------------
    # Páginas e API REST
    # ------------------------------------------------------------------
    @app.get("/")
    def index():
        return render_template(
            "index.html",
            version=APP_VERSION,
            protocol_version=PROTOCOL_VERSION,
        )

    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "status": "ok",
                "version": APP_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "session_active": state.active,
            }
        )

    @app.get("/api/config")
    def public_config():
        config = settings.public_dict()
        config["serial_ports_detected"] = list_serial_ports()
        return jsonify(config)

    @app.get("/api/status")
    def status():
        snapshot = processor.snapshot()
        snapshot.pop("history", None)
        return jsonify(snapshot)

    @app.get("/api/serial/ports")
    def serial_ports():
        return jsonify(
            {
                "ports": list_serial_ports(),
                "default": settings.serial_port,
            }
        )

    @app.get("/api/sessions")
    def sessions():
        return jsonify({"sessions": list_recordings(settings.data_dir)})

    @app.get("/api/export")
    def export_csv():
        processor.flush_recording()
        session_name = (request.args.get("session_id") or "").strip()
        if session_name:
            if not session_name.endswith(".csv"):
                session_name += ".csv"
            if (
                not SAFE_SESSION_NAME.match(session_name)
                or ".." in session_name
                or session_name.endswith("_rejected.csv")
            ):
                return jsonify({"error": "nome de sessão inválido"}), 400
        else:
            recording = processor.current_recording
            if recording is not None:
                session_name = recording["file"]
            else:
                recordings = list_recordings(settings.data_dir)
                if not recordings:
                    return jsonify({"error": "nenhuma sessão registrada"}), 404
                session_name = recordings[0]["name"]

        path = (settings.data_dir / session_name).resolve()
        try:
            path.relative_to(settings.data_dir.resolve())
        except ValueError:
            return jsonify({"error": "caminho inválido"}), 400
        if not path.is_file():
            return jsonify({"error": "arquivo de sessão não encontrado"}), 404
        return send_from_directory(
            settings.data_dir,
            session_name,
            as_attachment=True,
            download_name=session_name,
        )

    @app.after_request
    def add_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------------
    # Eventos Socket.IO
    # ------------------------------------------------------------------
    @socketio.on("connect")
    def on_connect():
        logger.info("Navegador conectado via Socket.IO")
        emit("telemetry_snapshot", processor.snapshot())

    @socketio.on("disconnect")
    def on_disconnect(*_args):
        logger.info("Navegador desconectado do Socket.IO")

    @socketio.on("request_snapshot")
    def on_request_snapshot(*_args):
        emit("telemetry_snapshot", processor.snapshot())
        return {"ok": True}

    @socketio.on("start_session")
    def on_start_session(data):
        payload = data or {}
        mode = payload.get("mode", "simulation")
        options = payload.get("options") or {}
        try:
            status_payload = processor.start_session(mode, options)
        except SessionError as exc:
            logger.warning("Sessão não iniciada: %s", exc.message)
            emit(
                "telemetry_error",
                {
                    "code": exc.code,
                    "message": exc.message,
                    "severity": "error",
                    "source": "server",
                },
            )
            return {"ok": False, "code": exc.code, "error": exc.message}
        except Exception as exc:
            logger.exception("Erro inesperado ao iniciar sessão")
            emit(
                "telemetry_error",
                {
                    "code": "internal_error",
                    "message": f"erro interno ao iniciar sessão: {exc}",
                    "severity": "critical",
                    "source": "server",
                },
            )
            return {"ok": False, "code": "internal_error", "error": str(exc)}
        return {"ok": True, "session": status_payload}

    @socketio.on("stop_session")
    def on_stop_session(*_args):
        try:
            status_payload = processor.stop_session("user")
        except Exception as exc:
            logger.exception("Erro ao encerrar sessão")
            emit(
                "telemetry_error",
                {
                    "code": "internal_error",
                    "message": f"erro ao encerrar sessão: {exc}",
                    "severity": "critical",
                    "source": "server",
                },
            )
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "session": status_payload}

    @socketio.on("restart_simulation")
    def on_restart_simulation(data):
        payload = data or {}
        options = payload.get("options") or {}
        try:
            status_payload = processor.restart_simulation(options)
        except SessionError as exc:
            emit(
                "telemetry_error",
                {
                    "code": exc.code,
                    "message": exc.message,
                    "severity": "error",
                    "source": "server",
                },
            )
            return {"ok": False, "code": exc.code, "error": exc.message}
        except Exception as exc:
            logger.exception("Erro ao reiniciar simulação")
            emit(
                "telemetry_error",
                {
                    "code": "internal_error",
                    "message": f"erro ao reiniciar simulação: {exc}",
                    "severity": "critical",
                    "source": "server",
                },
            )
            return {"ok": False, "code": "internal_error", "error": str(exc)}
        return {"ok": True, "session": status_payload}

    return app, socketio, processor


def main() -> None:
    settings = Settings.from_env()
    app, socketio, processor = create_app(settings)
    logger = logging.getLogger("rocket")
    logger.info("Ground Station v%s em http://%s:%d", APP_VERSION, settings.host, settings.port)
    logger.info("Dados: %s | Logs: %s", settings.data_dir, settings.log_dir)
    try:
        socketio.run(
            app,
            host=settings.host,
            port=settings.port,
            debug=False,
            use_reloader=False,
            allow_unsafe_werkzeug=True,
        )
    except KeyboardInterrupt:
        logger.info("Interrupção solicitada pelo usuário")
    finally:
        processor.shutdown()
        logger.info("Servidor encerrado")


if __name__ == "__main__":
    main()
