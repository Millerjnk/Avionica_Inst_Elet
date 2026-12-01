/* Gráficos em tempo real (Chart.js local, sem animações e com buffer limitado). */
(function () {
  "use strict";

  const GRAVITY = 9.80665;
  const MAX_RAW_POINTS = 9000;      // 5 min a 30 Hz, suficiente para a janela máxima
  const MAX_VISIBLE_POINTS = 1600;  // teto de pontos desenhados por curva

  const COLORS = {
    baro: "#38bdf8",
    fused: "#a78bfa",
    x: "#fb7185",
    y: "#fbbf24",
    z: "#34d399",
    pressure: "#22d3ee",
    grid: "rgba(39, 64, 95, 0.45)",
    tick: "#7f95b3",
    text: "#b6c5da",
  };

  function isNum(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function fmt(value, digits) {
    if (!isNum(value)) return "—";
    return value.toFixed(digits);
  }

  const altitudeMaxPlugin = {
    id: "altitudeMaxLine",
    afterDatasetsDraw(chart) {
      const maxAltitude = chart.$maxAltitude;
      const yScale = chart.scales.y;
      if (!isNum(maxAltitude) || !yScale) return;
      if (maxAltitude < yScale.min || maxAltitude > yScale.max) return;

      const y = yScale.getPixelForValue(maxAltitude);
      const area = chart.chartArea;
      const ctx = chart.ctx;
      ctx.save();
      ctx.strokeStyle = "rgba(167, 139, 250, 0.55)";
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 5]);
      ctx.beginPath();
      ctx.moveTo(area.left, y);
      ctx.lineTo(area.right, y);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "rgba(196, 181, 253, 0.9)";
      ctx.font = "10px 'Cascadia Mono', Consolas, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "bottom";
      ctx.fillText(`MÁX ${maxAltitude.toFixed(0)} m`, area.right - 6, y - 4);
      ctx.restore();
    },
  };

  function baseOptions(yTitle, xTitle) {
    return {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      normalized: true,
      parsing: true,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      layout: { padding: { top: 6, right: 6, bottom: 0, left: 0 } },
      plugins: {
        legend: {
          display: true,
          position: "top",
          align: "end",
          labels: {
            color: COLORS.text,
            boxWidth: 8,
            boxHeight: 8,
            usePointStyle: true,
            pointStyle: "line",
            padding: 12,
            font: { size: 10 },
          },
        },
        tooltip: {
          backgroundColor: "rgba(5, 10, 20, 0.96)",
          borderColor: "#27405f",
          borderWidth: 1,
          titleColor: "#e8eef8",
          bodyColor: "#b6c5da",
          titleFont: { size: 11, family: "Cascadia Mono, Consolas, monospace" },
          bodyFont: { size: 11, family: "Cascadia Mono, Consolas, monospace" },
          displayColors: true,
          callbacks: {
            title(items) {
              if (!items.length) return "";
              return `t = ${Number(items[0].parsed.x).toFixed(2)} s`;
            },
            label(context) {
              const unit = context.dataset.unit || "";
              const value = context.parsed.y;
              return `${context.dataset.label}: ${fmt(value, 3)} ${unit}`.trim();
            },
          },
        },
      },
      scales: {
        x: {
          type: "linear",
          min: 0,
          grid: { color: COLORS.grid, drawTicks: false },
          border: { color: "#27405f" },
          ticks: {
            color: COLORS.tick,
            maxTicksLimit: 8,
            font: { size: 10, family: "Cascadia Mono, Consolas, monospace" },
            callback: (value) => `${value}s`,
          },
          title: {
            display: Boolean(xTitle),
            text: xTitle,
            color: COLORS.tick,
            font: { size: 9 },
          },
        },
        y: {
          grid: { color: COLORS.grid, drawTicks: false },
          border: { color: "#27405f" },
          ticks: {
            color: COLORS.tick,
            maxTicksLimit: 6,
            font: { size: 10, family: "Cascadia Mono, Consolas, monospace" },
          },
          title: {
            display: Boolean(yTitle),
            text: yTitle,
            color: COLORS.tick,
            font: { size: 9 },
          },
        },
      },
    };
  }

  class TelemetryCharts {
    constructor({ altitudeCanvas, accelCanvas, pressureCanvas }) {
      if (typeof window.Chart === "undefined") {
        throw new Error("Chart.js não foi carregado");
      }
      if (!altitudeCanvas || !accelCanvas || !pressureCanvas) {
        throw new Error("canvas dos gráficos não encontrado");
      }

      window.Chart.defaults.color = COLORS.tick;
      window.Chart.defaults.font.family =
        "'Segoe UI Variable', 'Segoe UI', system-ui, sans-serif";
      window.Chart.defaults.animation = false;

      this.windowS = 120;
      this.unit = "g";
      this.lastElapsed = 0;
      this._lastStats = null;
      this.raw = {
        altBaro: [],
        altFused: [],
        ax: [],
        ay: [],
        az: [],
        pressure: [],
      };

      this.altitudeChart = this._makeAltitudeChart(altitudeCanvas);
      this.accelChart = this._makeAccelChart(accelCanvas);
      this.pressureChart = this._makePressureChart(pressureCanvas);
    }

    _makeAltitudeChart(canvas) {
      const options = baseOptions("m", "");
      options.scales.y.title.text = "altitude (m)";
      options.plugins.tooltip.callbacks.label = (context) => {
        const value = fmt(context.parsed.y, 2);
        return `${context.dataset.label}: ${value} m`;
      };
      const chart = new window.Chart(canvas, {
        type: "line",
        data: {
          datasets: [
            {
              label: "Barométrica",
              data: [],
              borderColor: COLORS.baro,
              backgroundColor: "rgba(56, 189, 248, 0.12)",
              borderWidth: 1.6,
              pointRadius: 0,
              tension: 0.12,
              spanGaps: false,
            },
            {
              label: "Fundida",
              data: [],
              borderColor: COLORS.fused,
              backgroundColor: "rgba(167, 139, 250, 0.1)",
              borderWidth: 1.8,
              pointRadius: 0,
              tension: 0.12,
              spanGaps: false,
            },
          ],
        },
        options,
        plugins: [altitudeMaxPlugin],
      });
      chart.$maxAltitude = null;
      return chart;
    }

    _makeAccelChart(canvas) {
      const options = baseOptions("g", "");
      const mk = (label, color) => ({
        label,
        data: [],
        borderColor: color,
        backgroundColor: color,
        borderWidth: 1.5,
        pointRadius: 0,
        tension: 0.08,
        spanGaps: false,
        unit: "g",
      });
      return new window.Chart(canvas, {
        type: "line",
        data: {
          datasets: [mk("X", COLORS.x), mk("Y", COLORS.y), mk("Z", COLORS.z)],
        },
        options,
      });
    }

    _makePressureChart(canvas) {
      const options = baseOptions("hPa", "");
      options.plugins.tooltip.callbacks.label = (context) => {
        const value = fmt(context.parsed.y, 2);
        return `${context.dataset.label}: ${value} hPa`;
      };
      return new window.Chart(canvas, {
        type: "line",
        data: {
          datasets: [
            {
              label: "Pressão",
              data: [],
              borderColor: COLORS.pressure,
              backgroundColor: "rgba(34, 211, 238, 0.12)",
              fill: true,
              borderWidth: 1.5,
              pointRadius: 0,
              tension: 0.1,
              spanGaps: false,
            },
          ],
        },
        options,
      });
    }

    push(packet) {
      if (!packet || !isNum(packet.elapsed_s)) return;
      const x = packet.elapsed_s;
      this.lastElapsed = Math.max(this.lastElapsed, x);

      this._add("altBaro", x, packet.altitude_baro_m);
      this._add("altFused", x, packet.altitude_fused_m);
      this._add("ax", x, packet.accel_x_g);
      this._add("ay", x, packet.accel_y_g);
      this._add("az", x, packet.accel_z_g);
      this._add("pressure", x, packet.pressure_hpa);
    }

    _add(key, x, y) {
      if (!isNum(y)) return;
      const series = this.raw[key];
      series.push({ x, y });
      if (series.length > MAX_RAW_POINTS) {
        series.splice(0, series.length - MAX_RAW_POINTS);
      }
    }

    loadHistory(history, stats) {
      this.clear();
      if (Array.isArray(history)) {
        for (const packet of history) this.push(packet);
      }
      this.render(stats || this._lastStats);
    }

    clear() {
      for (const key of Object.keys(this.raw)) this.raw[key] = [];
      this.lastElapsed = 0;
      this._lastStats = null;
      this.altitudeChart.$maxAltitude = null;
      this._applyVisibleData();
      this._updateCharts();
    }

    setWindow(seconds) {
      const value = Number(seconds);
      if (!Number.isFinite(value) || value <= 0) return;
      this.windowS = value;
      this._applyVisibleData();
      this._updateCharts();
    }

    setUnit(unit) {
      this.unit = unit === "mps2" ? "mps2" : "g";
      this._applyVisibleData();
      this._updateCharts();
    }

    render(stats) {
      if (stats) this._lastStats = stats;
      const maxAltitude =
        stats && isNum(stats.max_altitude_relative_m)
          ? stats.max_altitude_relative_m
          : stats && isNum(stats.max_altitude_m)
            ? stats.max_altitude_m
            : null;
      this.altitudeChart.$maxAltitude = maxAltitude;
      this._applyVisibleData();
      this._updateCharts();
    }

    _applyVisibleData() {
      const xMax = this.lastElapsed;
      const xMin = Math.max(0, xMax - this.windowS);
      const altitude = this.altitudeChart.data.datasets;
      altitude[0].data = this._visible(this.raw.altBaro, xMin);
      altitude[1].data = this._visible(this.raw.altFused, xMin);

      const factor = this.unit === "mps2" ? GRAVITY : 1;
      const accel = this.accelChart.data.datasets;
      const accelRaw = [this.raw.ax, this.raw.ay, this.raw.az];
      for (let i = 0; i < accel.length; i += 1) {
        accel[i].unit = this.unit === "mps2" ? "m/s²" : "g";
        accel[i].data = this._visible(accelRaw[i], xMin).map((point) => ({
          x: point.x,
          y: point.y * factor,
        }));
      }

      this.pressureChart.data.datasets[0].data = this._visible(
        this.raw.pressure,
        xMin,
      );

      const span = Math.max(xMax, 5);
      const xScaleMin = Math.max(0, xMax - this.windowS);
      for (const chart of [this.altitudeChart, this.accelChart, this.pressureChart]) {
        chart.options.scales.x.min = xScaleMin;
        chart.options.scales.x.max = Math.max(span, xScaleMin + 1);
      }

      this.accelChart.options.scales.y.title.text =
        this.unit === "mps2" ? "força específica (m/s²)" : "força específica (g)";
    }

    _visible(series, xMin) {
      const filtered = series.filter((point) => point.x >= xMin);
      if (filtered.length <= MAX_VISIBLE_POINTS) return filtered;
      const step = Math.ceil(filtered.length / MAX_VISIBLE_POINTS);
      const result = [];
      for (let i = 0; i < filtered.length; i += step) result.push(filtered[i]);
      const last = filtered[filtered.length - 1];
      if (result[result.length - 1] !== last) result.push(last);
      return result;
    }

    _updateCharts() {
      this.altitudeChart.update("none");
      this.accelChart.update("none");
      this.pressureChart.update("none");
    }
  }

  window.TelemetryCharts = TelemetryCharts;
  window.TELEMETRY_GRAVITY = GRAVITY;
})();
