/* Dashboard da estação terrestre: Socket.IO, controles e renderização a 10 Hz. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const MAX_VISUAL_BUFFER = 1200;
  const MAX_EVENT_ITEMS = 90;
  const GRAVITY = window.TELEMETRY_GRAVITY || 9.80665;

  const PHASE_LABELS = {
    PAD: "Na plataforma",
    POWERED: "Subida propulsionada",
    COAST: "Subida por inércia",
    DESCENT: "Descida",
    LANDED: "Pouso",
  };

  const state = {
    socket: null,
    connected: false,
    config: null,
    staleAfterMs: 3000,
    mode: "simulation",
    unit: "g",
    session: null,
    sessionId: null,
    sessionMode: null,
    sessionDurationS: 0,
    sessionTimerStamp: 0,
    stats: null,
    connections: { serial: {}, simulator: {} },
    recording: null,
    lastPacket: null,
    lastVisualPacket: null,
    lastPacketLocal: 0,
    visualBuffer: [],
    paused: false,
    pausedSince: 0,
    droppedWhilePaused: 0,
    charts: null,
    needsResync: true,
    historySessionId: null,
    lastConnectErrorLog: 0,
    lastToastByCode: {},
    pendingAction: false,
    pendingTimer: null,
    lastPhase: null,
  };

  function isNum(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function fmt(value, digits) {
    return isNum(value) ? value.toFixed(digits) : "—";
  }

  function setText(id, value) {
    const element = $(id);
    if (element) element.textContent = value;
  }

  function setUnavailable(id, unavailable) {
    const element = $(id);
    if (!element) return;
    const container = element.closest(".kpi-value");
    if (container) container.classList.toggle("is-unavailable", Boolean(unavailable));
  }

  function nowClock() {
    const date = new Date();
    return date.toLocaleTimeString("pt-BR", { hour12: false });
  }

  function addLog(kind, message) {
    const log = $("event-log");
    if (!log) return;
    const li = document.createElement("li");
    li.className = `is-${kind}`;
    const time = document.createElement("time");
    time.textContent = nowClock();
    const text = document.createElement("span");
    text.textContent = message;
    li.append(time, text);
    log.prepend(li);
    while (log.children.length > MAX_EVENT_ITEMS) {
      log.removeChild(log.lastElementChild);
    }
  }

  function toast(kind, title, message, duration = 5000) {
    const container = $("toast-container");
    if (!container) return;
    const element = document.createElement("div");
    element.className = `toast is-${kind}`;
    const strong = document.createElement("strong");
    strong.textContent = title;
    const body = document.createElement("span");
    body.textContent = message;
    element.append(strong, body);
    container.appendChild(element);
    window.setTimeout(() => {
      if (element.parentNode === container) container.removeChild(element);
    }, duration);
  }

  function toastThrottled(code, kind, title, message, intervalMs = 4000) {
    const now = Date.now();
    if (now - (state.lastToastByCode[code] || 0) < intervalMs) return;
    state.lastToastByCode[code] = now;
    toast(kind, title, message);
  }

  // -------------------------------------------------------------------------
  // Tempo / estado da sessão
  // -------------------------------------------------------------------------
  function formatDuration(totalSeconds) {
    const value = Math.max(0, Math.floor(totalSeconds));
    const hours = Math.floor(value / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    const seconds = value % 60;
    return [hours, minutes, seconds].map((part) => String(part).padStart(2, "0")).join(":");
  }

  function updateTimer() {
    if (!state.session) {
      setText("session-timer", "T+ 00:00:00");
      return;
    }
    let seconds = state.sessionDurationS;
    if (state.session.active) {
      seconds += (performance.now() - state.sessionTimerStamp) / 1000;
    }
    setText("session-timer", `T+ ${formatDuration(seconds)}`);
  }

  function updateStaleBanner() {
    const banner = $("stale-banner");
    if (!banner) return;
    const show = (text, pausedStyle) => {
      banner.classList.remove("hidden");
      banner.classList.toggle("is-paused", Boolean(pausedStyle));
      setText("stale-text", text);
    };

    if (state.session && state.session.active) {
      if (state.paused) {
        show("VISUALIZAÇÃO PAUSADA — a aquisição e o registro continuam em segundo plano.", true);
        return;
      }
      if (!state.connected) {
        show("SEM CONEXÃO COM O SERVIDOR — a última leitura recebida está congelada.");
        return;
      }
      if (!state.lastPacketLocal) {
        show("AGUARDANDO TELEMETRIA — sessão ativa, nenhum pacote recebido ainda.");
        return;
      }
      const ageMs = performance.now() - state.lastPacketLocal;
      if (ageMs > state.staleAfterMs) {
        show(`DADOS DESATUALIZADOS — último pacote há ${(ageMs / 1000).toFixed(1)} s.`);
        return;
      }
      banner.classList.add("hidden");
      return;
    }

    if (state.sessionId) {
      show("SESSÃO ENCERRADA — valores congelados da última leitura; o CSV permanece gravado.", true);
    } else {
      banner.classList.add("hidden");
    }
  }

  // -------------------------------------------------------------------------
  // Sessão / conexões
  // -------------------------------------------------------------------------
  function applySession(session, payloadStats) {
    if (!session) return;
    const previous = state.session;
    const incomingId = session.session_id || null;
    const isNewSession = Boolean(incomingId && incomingId !== state.sessionId);
    const wasActive = Boolean(previous && previous.active);

    state.session = session;
    state.sessionId = incomingId;
    state.sessionMode = session.mode || null;
    state.sessionDurationS = isNum(session.duration_s) ? session.duration_s : 0;
    state.sessionTimerStamp = performance.now();
    if (payloadStats) state.stats = payloadStats;

    if (isNewSession) {
      state.visualBuffer = [];
      state.lastVisualPacket = null;
      state.lastPacket = null;
      state.lastPacketLocal = 0;
      state.lastPhase = null;
      state.historySessionId = null;
      if (state.charts) state.charts.clear();
      if (window.RocketOrientation) window.RocketOrientation.clear();
      addLog("ok", `Sessão iniciada: ${incomingId} (${session.mode === "simulation" ? "simulação" : "real"})`);
    }

    if (session.active) {
      document.getElementById("app").classList.remove("session-inactive");
      setText("session-chip", incomingId || "—");
      const chip = $("session-chip");
      if (chip) chip.title = incomingId || "";
      const badge = $("mode-badge");
      if (badge) {
        badge.classList.remove("is-idle", "is-inactive", "is-simulation", "is-real");
        if (session.mode === "simulation") {
          badge.classList.add("is-simulation");
          badge.textContent = "SIMULAÇÃO";
        } else {
          badge.classList.add("is-real");
          badge.textContent = "REAL";
        }
      }
      $("sim-banner").classList.toggle("hidden", session.mode !== "simulation");

      $("start-btn").disabled = true;
      $("stop-btn").disabled = false;
      $("restart-btn").disabled = session.mode !== "simulation";
      $("pause-btn").disabled = false;
      $("serial-port").disabled = true;
      document.querySelectorAll("#mode-selector .seg").forEach((button) => {
        button.disabled = true;
        button.classList.toggle("is-active", button.dataset.mode === session.mode);
      });
      setText("footer-recording", `sessão ${incomingId}`);

      if (!wasActive) addLog("info", `Aquisição ativa em modo ${session.mode === "simulation" ? "simulação" : "real"}.`);
    } else {
      document.getElementById("app").classList.add("session-inactive");
      const badge = $("mode-badge");
      if (badge) {
        badge.classList.remove("is-idle", "is-inactive", "is-simulation", "is-real");
        badge.classList.add(incomingId ? "is-inactive" : "is-idle");
        badge.textContent = incomingId ? "ENCERRADA" : "STANDBY";
      }
      setText("session-chip", incomingId || "SEM SESSÃO");
      $("sim-banner").classList.add("hidden");
      $("start-btn").disabled = false;
      $("stop-btn").disabled = true;
      $("restart-btn").disabled = true;
      $("pause-btn").disabled = true;
      $("serial-port").disabled = false;
      document.querySelectorAll("#mode-selector .seg").forEach((button) => {
        button.disabled = false;
      });
      if (state.paused) setPaused(false, { silent: true });

      if (wasActive) {
        const reason = session.stopped_reason || session.reason || "encerrada";
        addLog("warn", `Sessão encerrada (${reason}).`);
        toast("warn", "SESSÃO ENCERRADA", `Registro finalizado: ${reason}.`);
      }
      if (incomingId) setText("footer-recording", `última sessão ${incomingId}`);
    }

    if (isNewSession) {
      state.sessionId = incomingId;
      state.historySessionId = null;
    }
    updateTimer();
    updateStaleBanner();
  }

  function applyConnections(connections) {
    if (!connections) return;
    if (connections.serial) state.connections.serial = connections.serial;
    if (connections.simulator) state.connections.simulator = connections.simulator;
    updateConnectionUI();
  }

  function statusClassFor(connectionState) {
    switch (connectionState) {
      case "connected":
      case "running":
        return "status-ok";
      case "connecting":
      case "starting":
      case "reconnecting":
        return "status-warn";
      case "error":
      case "failed":
        return "status-bad";
      default:
        return "status-idle";
    }
  }

  function serialLabel(connection) {
    switch (connection.state) {
      case "connected":
        return "CONECTADO";
      case "connecting":
        return "CONECTANDO";
      case "reconnecting":
        return "RECONECTANDO";
      case "error":
        return "ERRO";
      default:
        return "OFFLINE";
    }
  }

  function updateConnectionUI() {
    const serial = state.connections.serial || {};
    const serialEl = $("serial-status");
    if (serialEl) {
      serialEl.textContent = serialLabel(serial);
      serialEl.className = `status ${statusClassFor(serial.state)}`;
      serialEl.title = serial.message || "";
    }
    const wsEl = $("ws-status");
    if (wsEl) {
      wsEl.textContent = state.connected ? "ONLINE" : "OFFLINE";
      wsEl.className = `status ${state.connected ? "status-ok" : "status-bad"}`;
    }

    const serialComm = $("comm-serial");
    if (serialComm) {
      serialComm.textContent = `${serialLabel(serial)}${serial.port ? ` · ${serial.port}` : ""}`;
      serialComm.title = serial.message || "";
    }
    const wsComm = $("comm-ws");
    if (wsComm) wsComm.textContent = state.connected ? "conectado" : "offline";
    const source = $("comm-source");
    if (source) {
      source.textContent = state.session && state.session.active
        ? state.session.mode === "simulation"
          ? "SIMULAÇÃO"
          : "SERIAL"
        : "—";
    }
  }

  function applyRecording(recording) {
    state.recording = recording || null;
    const entry = $("comm-recording");
    if (!entry) return;
    if (recording && recording.file) {
      entry.textContent = `${recording.file} · ${recording.rows || 0} linhas`;
      entry.title = entry.textContent;
      setText("footer-recording", recording.file);
    } else {
      entry.textContent = state.session && state.session.active ? "aguardando arquivo…" : "—";
    }
  }

  // -------------------------------------------------------------------------
  // Leitura dos indicadores
  // -------------------------------------------------------------------------
  function updateReadouts(packet) {
    const hasPacket = Boolean(packet);
    setUnavailable("kpi-altitude", !hasPacket);
    setUnavailable("kpi-max", !hasPacket);
    setUnavailable("kpi-accel", !hasPacket);
    setUnavailable("kpi-pressure", !hasPacket);
    setUnavailable("kpi-temperature", !hasPacket);

    if (!hasPacket) {
      ["kpi-altitude", "kpi-altitude-baro", "kpi-altitude-rel", "kpi-max", "kpi-max-abs",
        "kpi-accel", "kpi-accel-x", "kpi-accel-y", "kpi-accel-z", "kpi-pressure",
        "kpi-temperature", "comm-rssi", "comm-snr"].forEach((id) => setText(id, "—"));
      return;
    }

    const fused = packet.altitude_fused_m;
    const baro = packet.altitude_baro_m;
    const currentAltitude = isNum(fused) ? fused : baro;
    setText("kpi-altitude", fmt(currentAltitude, 1));
    setText("kpi-altitude-baro", isNum(baro) ? `${baro.toFixed(1)} m` : "n/d");
    setText(
      "kpi-altitude-rel",
      isNum(packet.altitude_relative_m) ? `${packet.altitude_relative_m.toFixed(1)} m` : "n/d",
    );

    const stats = state.stats || {};
    const maxRelative = stats.max_altitude_relative_m;
    const maxAbsolute = stats.max_altitude_m;
    const maxValue = isNum(maxRelative) ? maxRelative : maxAbsolute;
    setText("kpi-max", isNum(maxValue) ? maxValue.toFixed(0) : "—");
    setText("kpi-max-abs", isNum(maxAbsolute) ? `${maxAbsolute.toFixed(0)} m` : "n/d");
    setText("max-reference-label", isNum(maxRelative) ? "relativa" : "absoluta");
    const badge = $("altitude-max-badge");
    if (badge) badge.textContent = isNum(maxValue) ? `máx ${maxValue.toFixed(0)} m` : "máx —";
    setText("phase-label", PHASE_LABELS[packet.flight_phase] || "fase —");

    const factor = state.unit === "mps2" ? GRAVITY : 1;
    const digits = state.unit === "mps2" ? 2 : 3;
    const magnitude = packet.accel_magnitude_g;
    setText("kpi-accel", isNum(magnitude) ? (magnitude * factor).toFixed(digits) : "—");
    setText("kpi-accel-unit", state.unit === "mps2" ? "m/s²" : "g");
    setText("kpi-accel-x", isNum(packet.accel_x_g) ? (packet.accel_x_g * factor).toFixed(digits) : "—");
    setText("kpi-accel-y", isNum(packet.accel_y_g) ? (packet.accel_y_g * factor).toFixed(digits) : "—");
    setText("kpi-accel-z", isNum(packet.accel_z_g) ? (packet.accel_z_g * factor).toFixed(digits) : "—");
    setText("accel-unit-badge", state.unit === "mps2" ? "m/s²" : "g");
    setText(
      "accel-chart-subtitle",
      state.unit === "mps2"
        ? "Força específica no referencial do corpo · m/s²"
        : "Força específica no referencial do corpo · g",
    );

    setText("kpi-pressure", fmt(packet.pressure_hpa, 2));
    setText("kpi-temperature", fmt(packet.temperature_c, 1));

    setText("comm-rssi", isNum(packet.rssi_dbm) ? `${packet.rssi_dbm.toFixed(1)} dBm` : "n/d");
    setText("comm-snr", isNum(packet.snr_db) ? `${packet.snr_db.toFixed(1)} dB` : "n/d");
    updateOrientation(packet);
  }

  function updateOrientation(packet) {
    const api = window.RocketOrientation;
    if (!api) return;
    if (!packet || !packet.quaternion) {
      api.update(null);
      return;
    }
    const hasEuler =
      isNum(packet.roll_deg) && isNum(packet.pitch_deg) && isNum(packet.yaw_deg);
    api.update(
      packet.quaternion,
      hasEuler
        ? { roll: packet.roll_deg, pitch: packet.pitch_deg, yaw: packet.yaw_deg }
        : null,
    );
  }

  function updateStatsUI() {
    const stats = state.stats || {};
    const rate = isNum(stats.rate_hz) ? stats.rate_hz : 0;
    const received = isNum(stats.packets_received) ? stats.packets_received : 0;
    const lost = isNum(stats.packets_lost_estimate) ? stats.packets_lost_estimate : 0;
    const lossRate = isNum(stats.packets_loss_rate) ? stats.packets_loss_rate * 100 : 0;

    setText("rate-value", `${rate.toFixed(1)} Hz`);
    setText("packets-value", String(received));
    setText("loss-value", `${lost} · ${lossRate.toFixed(1)}%`);

    setText("comm-received", String(received));
    setText("comm-accepted", String(isNum(stats.packets_accepted) ? stats.packets_accepted : 0));
    setText("comm-lost", String(lost));
    setText("comm-loss-rate", `${lossRate.toFixed(2)}%`);
    setText("comm-invalid", String(isNum(stats.packets_invalid) ? stats.packets_invalid : 0));
    setText("comm-duplicate", String(isNum(stats.packets_duplicate) ? stats.packets_duplicate : 0));
    setText(
      "comm-out-of-order",
      String(isNum(stats.packets_out_of_order) ? stats.packets_out_of_order : 0),
    );

    const last = $("comm-last");
    if (last) {
      if (state.session && state.session.active && state.lastPacketLocal) {
        const age = (performance.now() - state.lastPacketLocal) / 1000;
        last.textContent = age < 60 ? `há ${age.toFixed(1)} s` : `há ${(age / 60).toFixed(1)} min`;
      } else {
        last.textContent = "—";
      }
    }
    updateConnectionUI();
  }

  // -------------------------------------------------------------------------
  // Renderização a 10 Hz
  // -------------------------------------------------------------------------
  function renderFrame() {
    if (!state.paused && state.visualBuffer.length) {
      const buffer = state.visualBuffer;
      state.visualBuffer = [];
      for (const packet of buffer) {
        if (state.charts) state.charts.push(packet);
      }
      state.lastVisualPacket = buffer[buffer.length - 1];
      if (state.charts) state.charts.render(state.stats);
      updateReadouts(state.lastVisualPacket);
    } else if (!state.lastVisualPacket && state.lastPacket && !state.paused) {
      state.lastVisualPacket = state.lastPacket;
      updateReadouts(state.lastVisualPacket);
      if (state.charts) state.charts.render(state.stats);
    }

    updateStatsUI();
    updateStaleBanner();
  }

  // -------------------------------------------------------------------------
  // Socket.IO
  // -------------------------------------------------------------------------
  function connectSocket() {
    if (typeof window.io !== "function") {
      toast("error", "SOCKET.IO AUSENTE", "O arquivo local do cliente Socket.IO não foi carregado.");
      addLog("error", "Cliente Socket.IO não carregado.");
      return;
    }

    const socket = window.io({
      transports: ["websocket", "polling"],
      reconnection: true,
      reconnectionDelay: 800,
      reconnectionDelayMax: 5000,
      timeout: 10000,
    });
    state.socket = socket;

    socket.on("connect", () => {
      state.connected = true;
      state.needsResync = true;
      updateConnectionUI();
      addLog("ok", "WebSocket conectado.");
      socket.emit("request_snapshot");
      updateStaleBanner();
    });

    socket.on("disconnect", (reason) => {
      state.connected = false;
      updateConnectionUI();
      addLog("warn", `WebSocket desconectado (${reason}).`);
      updateStaleBanner();
    });

    socket.on("connect_error", (error) => {
      state.connected = false;
      updateConnectionUI();
      const now = Date.now();
      if (now - state.lastConnectErrorLog > 5000) {
        state.lastConnectErrorLog = now;
        addLog("error", `Falha de conexão WebSocket: ${error.message || error}`);
      }
      updateStaleBanner();
    });

    socket.on("telemetry_snapshot", (data) => {
      if (!data) return;
      applyConnections(data.connections);
      state.stats = data.stats || state.stats;
      applySession(data.session, data.stats);
      applyRecording(data.recording);
      const history = Array.isArray(data.history) ? data.history : [];
      const incomingId = data.session ? data.session.session_id : null;
      if (
        state.needsResync ||
        state.historySessionId !== incomingId ||
        (history.length && !state.historySessionId)
      ) {
        state.visualBuffer = [];
        if (state.charts) state.charts.loadHistory(history, state.stats);
        state.historySessionId = incomingId;
        state.needsResync = false;
      }
      if (data.latest) {
        state.lastPacket = data.latest;
        state.lastVisualPacket = data.latest;
        const age = state.stats && isNum(state.stats.last_packet_age_s)
          ? state.stats.last_packet_age_s
          : null;
        state.lastPacketLocal = isNum(age) ? performance.now() - age * 1000 : 0;
        updateReadouts(data.latest);
      }
      updateStatsUI();
      updateTimer();
      updateStaleBanner();
      addLog("info", `Estado sincronizado (${history.length} pontos históricos).`);
    });

    socket.on("session_status", (data) => {
      if (!data) return;
      applySession(data, data.stats);
      applyRecording(data.recording);
      applyConnections(data.connections);
      updateStatsUI();
      updateStaleBanner();
    });

    socket.on("connection_status", (data) => {
      if (!data || !data.source) return;
      const previous = state.connections[data.source] || {};
      state.connections[data.source] = data;
      const changed = previous.state !== data.state || previous.phase !== data.phase;
      if (changed && data.source === "serial") {
        if (data.state === "connected") {
          addLog("ok", `Serial conectada em ${data.port || "porta configurada"}.`);
        } else if (data.state === "reconnecting") {
          addLog("warn", data.message || "Reconectando à porta serial…");
          toastThrottled("serial-reconnect", "warn", "SERIAL DESCONECTADA", data.message || "Tentando reconectar.");
        } else if (data.state === "error") {
          addLog("error", data.message || "Erro na conexão serial.");
        }
      }
      if (changed && data.source === "simulator" && data.phase) {
        addLog("info", `Fase simulada: ${data.phase_label || data.phase}.`);
      }
      updateConnectionUI();
    });

    socket.on("telemetry_update", (data) => {
      if (!data || !data.packet) return;
      if (state.sessionId && data.session_id && data.session_id !== state.sessionId) {
        return; // pacote de uma sessão anterior
      }
      state.stats = data.stats || state.stats;
      state.lastPacket = data.packet;
      state.lastPacketLocal = performance.now();
      if (state.visualBuffer.length >= MAX_VISUAL_BUFFER) {
        const removed = state.visualBuffer.length - MAX_VISUAL_BUFFER + 1;
        state.visualBuffer.splice(0, removed);
        state.droppedWhilePaused += removed;
        toastThrottled(
          "visual-buffer",
          "warn",
          "BUFFER VISUAL LIMITADO",
          "A renderização não acompanhou a chegada de dados; o CSV continua registrando tudo.",
        );
      }
      state.visualBuffer.push(data.packet);
      if (data.packet.flight_phase && data.packet.flight_phase !== state.lastPhase) {
        state.lastPhase = data.packet.flight_phase;
        addLog("info", `Fase: ${PHASE_LABELS[state.lastPhase] || state.lastPhase}.`);
      }
    });

    socket.on("telemetry_error", (data) => {
      if (!data) return;
      const kind = data.severity === "critical" ? "error" : data.severity === "warning" ? "warn" : "info";
      const suffix = data.suppressed_since_last
        ? ` (${data.suppressed_since_last} ocorrência(s) suprimida(s))`
        : "";
      addLog(kind, `${data.message}${suffix}`);
      if (data.severity === "critical" || data.code === "invalid_packet" || data.code === "packet_loss") {
        toastThrottled(
          `err-${data.code}`,
          kind,
          String(data.code || "TELEMETRIA").toUpperCase().replaceAll("_", " "),
          `${data.message}${suffix}`,
        );
      }
    });
  }

  // -------------------------------------------------------------------------
  // Controles
  // -------------------------------------------------------------------------
  function setMode(mode) {
    if (state.session && state.session.active) {
      toast("warn", "SESSÃO ATIVA", "Encerre a sessão antes de alterar o modo.");
      return;
    }
    state.mode = mode === "real" ? "real" : "simulation";
    document.querySelectorAll("#mode-selector .seg").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.mode === state.mode);
    });
    $("serial-controls").classList.toggle("hidden", state.mode !== "real");
    $("sim-params").classList.toggle("hidden", state.mode !== "simulation");
  }

  function readSimOptions() {
    const read = (id) => {
      const raw = $(id).value.trim();
      return raw === "" ? null : Number(raw);
    };
    const options = {
      rate_hz: read("sim-rate"),
      duration_s: read("sim-duration"),
      apogee_m: read("sim-apogee"),
      noise: read("sim-noise"),
      loss_probability: read("sim-loss"),
      seed: read("sim-seed"),
    };
    for (const [key, value] of Object.entries(options)) {
      if (value !== null && !Number.isFinite(value)) {
        throw new Error(`parâmetro inválido: ${key}`);
      }
    }
    return options;
  }

  function setPending(pending) {
    state.pendingAction = pending;
    if (state.pendingTimer) {
      window.clearTimeout(state.pendingTimer);
      state.pendingTimer = null;
    }
    if (!pending) return;
    state.pendingTimer = window.setTimeout(() => {
      state.pendingAction = false;
      addLog("warn", "O servidor não confirmou a operação em 8 s.");
      toast("warn", "SEM RESPOSTA", "O servidor não confirmou a operação. Verifique a conexão.");
    }, 8000);
  }

  function startSession() {
    if (state.pendingAction) return;
    if (!state.socket || !state.connected) {
      toast("error", "SEM CONEXÃO", "O WebSocket com o servidor não está conectado.");
      return;
    }
    let options;
    try {
      options = state.mode === "simulation" ? readSimOptions() : {
        port: $("serial-port").value,
        baudrate: 115200,
      };
    } catch (error) {
      toast("error", "PARÂMETROS INVÁLIDOS", error.message);
      return;
    }
    if (state.mode === "real" && !options.port) {
      toast("error", "PORTA SERIAL", "Selecione uma porta serial para o modo REAL.");
      return;
    }

    setPending(true);
    state.socket.emit("start_session", { mode: state.mode, options }, (response) => {
      setPending(false);
      if (!response || !response.ok) {
        addLog("error", `Falha ao iniciar: ${response ? response.error : "sem resposta"}.`);
        toast("error", "SESSÃO NÃO INICIADA", (response && response.error) || "Sem resposta do servidor.");
        return;
      }
      toast("ok", "SESSÃO INICIADA", `Modo ${state.mode === "simulation" ? "simulação" : "real"}.`);
    });
  }

  function stopSession() {
    if (state.pendingAction || !state.socket || !state.connected) return;
    setPending(true);
    state.socket.emit("stop_session", {}, (response) => {
      setPending(false);
      if (!response || !response.ok) {
        toast("error", "ERRO AO ENCERRAR", (response && response.error) || "Sem resposta do servidor.");
      }
    });
  }

  function restartSimulation() {
    if (state.pendingAction || !state.socket || !state.connected) return;
    let options;
    try {
      options = readSimOptions();
    } catch (error) {
      toast("error", "PARÂMETROS INVÁLIDOS", error.message);
      return;
    }
    setPending(true);
    state.socket.emit("restart_simulation", { options }, (response) => {
      setPending(false);
      if (!response || !response.ok) {
        toast("error", "NÃO FOI POSSÍVEL REINICIAR", (response && response.error) || "Sem resposta do servidor.");
        return;
      }
      toast("ok", "SIMULAÇÃO REINICIADA", "Nova sessão criada com os parâmetros atuais.");
    });
  }

  function setPaused(paused, options = {}) {
    state.paused = Boolean(paused);
    state.pausedSince = state.paused ? performance.now() : 0;
    $("pause-btn").textContent = state.paused ? "RETOMAR" : "PAUSAR";
    $("pause-btn").classList.toggle("btn-primary", state.paused);
    if (window.RocketOrientation) window.RocketOrientation.setPaused(state.paused);
    if (!options.silent) {
      addLog("info", state.paused ? "Visualização pausada; aquisição e registro continuam." : "Visualização retomada.");
    }
    if (!state.paused && state.visualBuffer.length) {
      addLog("info", `Retomando com ${state.visualBuffer.length} pacote(s) em buffer visual.`);
    }
    updateStaleBanner();
  }

  function setUnit(unit) {
    state.unit = unit === "mps2" ? "mps2" : "g";
    document.querySelectorAll("#unit-selector .seg").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.unit === state.unit);
    });
    if (state.charts) state.charts.setUnit(state.unit);
    updateReadouts(state.lastVisualPacket || state.lastPacket);
    try {
      window.localStorage.setItem("rocket.unit", state.unit);
    } catch (_error) {
      /* armazenamento local indisponível */
    }
  }

  function clearCharts() {
    if (state.charts) state.charts.clear();
    state.lastVisualPacket = null;
    addLog("info", "Gráficos limpos localmente. O CSV não foi alterado.");
    toast("info", "GRÁFICOS LIMPOS", "A visualização foi limpa; os registros em CSV continuam intactos.");
  }

  function exportCsv() {
    addLog("info", "Solicitando exportação do CSV…");
    window.location.href = "/api/export";
  }

  // -------------------------------------------------------------------------
  // Portas / configuração
  // -------------------------------------------------------------------------
  function fillPorts(ports, defaultPort) {
    const select = $("serial-port");
    if (!select) return;
    const previous = select.value;
    select.innerHTML = "";
    if (!Array.isArray(ports) || ports.length === 0) {
      const option = document.createElement("option");
      option.value = defaultPort || "";
      option.textContent = defaultPort
        ? `${defaultPort} — não detectada`
        : "Nenhuma porta detectada";
      select.appendChild(option);
    } else {
      for (const port of ports) {
        const option = document.createElement("option");
        option.value = port.device;
        option.textContent = `${port.device}${port.description ? ` — ${port.description}` : ""}`;
        option.title = port.hwid || "";
        select.appendChild(option);
      }
      const preferred = ports.some((port) => port.device === previous)
        ? previous
        : ports.some((port) => port.device === defaultPort)
          ? defaultPort
          : ports[0].device;
      select.value = preferred;
    }
  }

  async function refreshPorts(showToast = true) {
    try {
      const response = await fetch("/api/serial/ports", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      fillPorts(data.ports, data.default);
      if (showToast) toast("info", "PORTAS ATUALIZADAS", `${(data.ports || []).length} porta(s) detectada(s).`);
    } catch (error) {
      addLog("warn", `Falha ao listar portas seriais: ${error.message}`);
      if (showToast) toast("warn", "PORTAS SERIAIS", "Não foi possível listar as portas.");
    }
  }

  async function loadConfig() {
    try {
      const response = await fetch("/api/config", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const config = await response.json();
      state.config = config;
      if (isNum(config.stale_after_s)) state.staleAfterMs = config.stale_after_s * 1000;
      const defaults = config.simulator_defaults || {};
      const apply = (id, value) => {
        if (value !== null && value !== undefined) $(id).value = value;
      };
      apply("sim-rate", defaults.rate_hz);
      apply("sim-duration", defaults.duration_s);
      apply("sim-apogee", defaults.apogee_m);
      apply("sim-noise", defaults.noise);
      apply("sim-loss", defaults.loss_probability);
      if (defaults.seed !== null && defaults.seed !== undefined) apply("sim-seed", defaults.seed);
      fillPorts(config.serial_ports_detected || [], config.serial_port);
    } catch (error) {
      addLog("warn", `Não foi possível carregar a configuração: ${error.message}`);
    }
  }

  // -------------------------------------------------------------------------
  // Inicialização
  // -------------------------------------------------------------------------
  function bindControls() {
    document.querySelectorAll("#mode-selector .seg").forEach((button) => {
      button.addEventListener("click", () => setMode(button.dataset.mode));
    });

    $("start-btn").addEventListener("click", startSession);
    $("stop-btn").addEventListener("click", stopSession);
    $("restart-btn").addEventListener("click", restartSimulation);
    $("pause-btn").addEventListener("click", () => setPaused(!state.paused));
    $("clear-btn").addEventListener("click", clearCharts);
    $("export-btn").addEventListener("click", exportCsv);
    $("refresh-ports").addEventListener("click", () => refreshPorts(true));
    $("clear-events").addEventListener("click", () => {
      $("event-log").innerHTML = "";
    });

    document.querySelectorAll("#unit-selector .seg").forEach((button) => {
      button.addEventListener("click", () => setUnit(button.dataset.unit));
    });

    $("chart-window").addEventListener("change", (event) => {
      const seconds = Number(event.target.value);
      if (state.charts) state.charts.setWindow(seconds);
      try {
        window.localStorage.setItem("rocket.window", String(seconds));
      } catch (_error) {
        /* armazenamento local indisponível */
      }
    });

    window.addEventListener("rocket-orientation-ready", () => {
      const packet = state.lastVisualPacket || state.lastPacket;
      if (packet) updateOrientation(packet);
    });
  }

  function restorePreferences() {
    try {
      const unit = window.localStorage.getItem("rocket.unit");
      if (unit === "mps2" || unit === "g") {
        state.unit = unit;
        document.querySelectorAll("#unit-selector .seg").forEach((button) => {
          button.classList.toggle("is-active", button.dataset.unit === unit);
        });
        if (state.charts) state.charts.setUnit(unit);
      }
      const windowSeconds = Number(window.localStorage.getItem("rocket.window"));
      if (Number.isFinite(windowSeconds) && windowSeconds >= 10) {
        $("chart-window").value = String(windowSeconds);
        if (state.charts) state.charts.setWindow(windowSeconds);
      }
    } catch (_error) {
      /* armazenamento local indisponível */
    }
  }

  function init() {
    try {
      state.charts = new window.TelemetryCharts({
        altitudeCanvas: $("altitude-chart"),
        accelCanvas: $("accel-chart"),
        pressureCanvas: $("pressure-chart"),
      });
    } catch (error) {
      state.charts = null;
      toast("error", "GRÁFICOS INDISPONÍVEIS", error.message);
      addLog("error", `Falha ao inicializar gráficos: ${error.message}`);
    }

    bindControls();
    restorePreferences();
    setMode("simulation");
    updateConnectionUI();
    updateReadouts(null);
    updateStatsUI();
    loadConfig();
    connectSocket();

    window.setInterval(renderFrame, 100);
    window.setInterval(updateTimer, 250);
    addLog("info", "Ground Station pronta. Selecione o modo e inicie uma sessão.");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
