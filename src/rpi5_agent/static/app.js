(() => {
  "use strict";

  const THEME_STORAGE_KEY = "rpi5_agent_theme";
  const MAX_TREND_POINTS = 60;
  const MAX_EVENT_LOGS = 100;

  const SCENARIO_LABELS = {
    healthy: "healthy — 정상 기준선",
    bms_timeout: "bms_timeout — BMS 데이터 갱신 지연",
    bus_off: "bus_off — 로컬 CAN 어댑터 Bus-Off",
    ecu_unresponsive: "ecu_unresponsive — 게이트웨이 무응답",
    ecu_rebooted: "ecu_rebooted — ECU 재부팅 감지",
    crash_recorded: "crash_recorded — 크래시 레코드 + 심벌 확인",
    crash_record_absent: "crash_record_absent — 저장 크래시 없음",
    crash_record_unsupported: "crash_record_unsupported — 크래시 조회 미지원",
    crash_record_timeout: "crash_record_timeout — 크래시 조회 시간 초과",
    crash_record_invalid: "crash_record_invalid — 크래시 프레임 손상",
    symbols_missing: "symbols_missing — ELF 심벌 누락",
    symbol_build_mismatch: "symbol_build_mismatch — 빌드 ID 불일치",
    debug_access_unavailable: "debug_access_unavailable — SWD 접근 차단",
  };

  const A_STATE_MAP = {
    0: { text: "0 · INIT", tone: "muted" },
    1: { text: "1 · NORMAL", tone: "ok" },
    2: { text: "2 · FAILSAFE", tone: "err" },
    3: { text: "3 · TEST", tone: "warn" },
  };

  const THERMAL_STATE_MAP = {
    0: { text: "0 · 정상 (<45°C)", tone: "ok" },
    1: { text: "1 · 경고 (45~55°C)", tone: "warn" },
    2: { text: "2 · 과온 (≥55°C)", tone: "warn" },
    3: { text: "3 · 불명 (센서 무효)", tone: "err" },
  };

  const FAN_STATE_MAP = {
    0: { text: "0 · INIT", tone: "muted" },
    1: { text: "1 · STOP", tone: "muted" },
    2: { text: "2 · RUN", tone: "ok" },
    3: { text: "3 · FAULT", tone: "err" },
    4: { text: "4 · TEST", tone: "warn" },
  };

  const BOARD_A_FAULT_BITS = [
    [0x01, "0x01 TEMP_SENSOR", "err"],
    [0x02, "bit1 RESERVED", "warn"],
    [0x04, "0x03 FAN_TIMEOUT", "err"],
    [0x08, "0x04 FAN_FAULT", "err"],
    [0x10, "0x05 DUTY_MISMATCH", "warn"],
    [0x20, "0x06 CAN_BUS_OFF", "err"],
    [0x40, "0x07 TASK_OVERRUN", "warn"],
    [0x80, "bit7 RESERVED", "warn"],
  ];

  const BOARD_B_FAULT_CODES = {
    0x01: "0x01 NO_ROTATION",
    0x02: "0x02 RPM_DEVIATION",
    0x03: "0x03 CMD_TIMEOUT",
  };

  const GPIO_SLOT_NAMES = [
    "hall_pulse",
    "board_a_heartbeat",
    "i2c_sda",
    "i2c_scl",
    "pwm_activity",
  ];

  const state = {
    mode: "fixture",
    specId: "-",
    profile: "product",
    llmEnabled: false,
    benchGpioAvailable: false,
    benchGpioDefaults: [],
    scenarios: [],
    requestInFlight: false,
    pollTimerId: null,
    gpioPreviewTimerId: null,
    gpioPreviewInFlight: false,
    trend: [],
    events: [],
    logFilterWarnOnly: false,
    prevFindingCodes: null,
    prevNodeStates: {},
    hadConnectionError: false,
  };

  const $ = (id) => document.getElementById(id);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makePill(text, tone = "muted") {
    return el("span", `pill pill-${tone}`, text);
  }

  function formatTime(date = new Date()) {
    const pad = (n, len = 2) => String(n).padStart(len, "0");
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`;
  }

  function initTheme() {
    let saved = null;
    try {
      saved = localStorage.getItem(THEME_STORAGE_KEY);
    } catch (_err) {
      saved = null;
    }
    const preferred =
      saved === "light" || saved === "dark"
        ? saved
        : window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
          ? "light"
          : "dark";
    applyTheme(preferred);
  }

  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const btn = $("theme-toggle");
    if (btn) {
      btn.textContent = theme === "dark" ? "라이트 테마" : "다크 테마";
    }
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch (_err) {
      // ignore storage errors
    }
    drawTrendChart();
  }

  function pushEvent(severity, message) {
    state.events.unshift({
      time: formatTime(),
      severity,
      message,
    });
    if (state.events.length > MAX_EVENT_LOGS) {
      state.events.length = MAX_EVENT_LOGS;
    }
    renderEventLog();
  }

  function renderEventLog() {
    const list = $("event-log-list");
    const countBadge = $("event-log-count");
    if (!list) return;
    list.replaceChildren();
    const filtered = state.logFilterWarnOnly
      ? state.events.filter((item) => item.severity !== "info")
      : state.events;
    countBadge.textContent = `${filtered.length}건`;

    if (filtered.length === 0) {
      const empty = el("li", "log-item");
      empty.append(
        el("span", "log-time mono", "--:--:--"),
        makePill("INFO", "muted"),
        el("span", "", "표시할 이벤트가 없습니다.")
      );
      list.appendChild(empty);
      return;
    }

    for (const entry of filtered) {
      const li = el("li", "log-item");
      const tone =
        entry.severity === "error" ? "err" : entry.severity === "warning" ? "warn" : "ok";
      li.append(
        el("span", "log-time mono", entry.time),
        makePill(entry.severity.toUpperCase(), tone),
        el("span", "", entry.message)
      );
      list.appendChild(li);
    }
  }

  function recordTransitionsFromDiagnosis(diag) {
    const findings = Array.isArray(diag.findings) ? diag.findings : [];
    const currentCodes = new Map(findings.map((f) => [f.code, f]));

    if (state.prevFindingCodes === null) {
      const nonInfo = findings.filter((f) => f.severity !== "info");
      if (nonInfo.length > 0) {
        const highest = nonInfo.some((f) => f.severity === "error") ? "error" : "warning";
        pushEvent(highest, `초기 이상 감지: ${nonInfo.map((f) => f.code).join(", ")}`);
      } else {
        pushEvent("info", `정상 상태 확인 (${findings.map((f) => f.code).join(", ") || "없음"})`);
      }
    } else {
      const added = findings.filter((f) => !state.prevFindingCodes.has(f.code));
      const resolved = [];
      for (const [code, prevItem] of state.prevFindingCodes.entries()) {
        if (!currentCodes.has(code) && prevItem.severity !== "info") {
          resolved.push(code);
        }
      }
      for (const item of added) {
        if (item.severity !== "info") {
          pushEvent(item.severity, `고장·경고 발생 [${item.code}]: ${item.message}`);
        }
      }
      if (resolved.length > 0) {
        pushEvent("info", `이상 해제·복구: ${resolved.join(", ")}`);
      }
    }
    state.prevFindingCodes = currentCodes;

    if (diag.assessment_specification_id === "aide-ecu-v1") {
      const evMap = new Map((diag.evidence || []).map((e) => [`${e.tool}:${e.target}`, e]));
      const bus = evMap.get("can.bus_state:can0") || evMap.get("can.bus_state:vcan0");
      const th = evMap.get("can.capture:a_thermal_status");
      const fan = evMap.get("can.capture:b_fan_status");

      const nextStates = {
        can_state: bus && bus.data ? bus.data.can_state : undefined,
        a_state: th && th.data ? th.data.a_state : undefined,
        thermal_state: th && th.data ? th.data.thermal_state : undefined,
        fan_state: fan && fan.data ? fan.data.fan_state : undefined,
      };

      for (const [key, val] of Object.entries(nextStates)) {
        if (val === undefined || val === null) continue;
        const prev = state.prevNodeStates[key];
        if (prev !== undefined && prev !== val) {
          const isAlert =
            (key === "a_state" && val === 2) ||
            (key === "fan_state" && val === 3) ||
            (key === "can_state" && val !== "ERROR-ACTIVE");
          pushEvent(isAlert ? "error" : "warning", `상태 전이 [${key}]: ${prev} → ${val}`);
        }
        state.prevNodeStates[key] = val;
      }
    }
  }

  async function fetchJson(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    let payload = null;
    try {
      payload = await resp.json();
    } catch (_err) {
      payload = null;
    }
    if (!resp.ok) {
      const detail = payload && payload.detail ? payload.detail : `HTTP ${resp.status}`;
      const error = new Error(detail);
      error.status = resp.status;
      throw error;
    }
    return payload;
  }

  function setAlert(message) {
    const banner = $("alert-banner");
    if (!message) {
      banner.classList.add("hidden");
      banner.textContent = "";
      return;
    }
    banner.textContent = message;
    banner.classList.remove("hidden");
  }

  function setButtonsBusy(busy) {
    $("refresh-now-btn").disabled = busy;
    $("run-scenario-btn").disabled = busy;
    $("verify-all-btn").disabled = busy;
    $("ai-analyze-btn").disabled = busy || !state.llmEnabled;
    if ($("gpio-diagnose-btn")) {
      $("gpio-diagnose-btn").disabled = busy || !state.benchGpioAvailable;
    }
  }

  function getSelectedGpioSlots() {
    const selected = [];
    document.querySelectorAll("[data-gpio-slot]").forEach((cb) => {
      if (cb.checked && !cb.disabled && cb.dataset.gpioSlot) {
        selected.push(cb.dataset.gpioSlot);
      }
    });
    return selected;
  }

  function updateGpioPanelBadge() {
    const badge = $("gpio-panel-badge");
    if (!badge) return;
    const count = getSelectedGpioSlots().length;
    if (count > 0) {
      badge.className = "pill pill-ok";
      badge.textContent = `선택 ${count}개`;
    } else {
      badge.className = "pill pill-muted";
      badge.textContent = "BENCH 전용 · 기본 미배선";
    }
  }

  function formatGpioSlotSummary(entry) {
    const levelText = entry.level === 1 ? "HIGH" : entry.level === 0 ? "LOW" : "-";
    const edges = typeof entry.edge_count === "number" ? entry.edge_count : 0;
    const freqText = typeof entry.freq_hz === "number" ? `${entry.freq_hz.toFixed(1)}Hz` : "-Hz";
    let tone = "ok";
    let suffix = `${freqText} · ${edges} edges`;
    if (entry.stuck_low) {
      tone = "err";
      suffix = `STUCK LOW · ${edges} edges`;
    } else if (entry.stuck_high) {
      tone = "warn";
      suffix = `STUCK HIGH · ${edges} edges`;
    }
    return { text: `${levelText} · ${suffix}`, tone };
  }

  function renderGpioPreview(payload) {
    const slots = (payload && payload.slots) || {};
    for (const name of GPIO_SLOT_NAMES) {
      const pill = $(`gpio-readout-${name}`);
      if (!pill) continue;
      const entry = slots[name];
      if (!entry) {
        pill.className = "pill pill-muted mono";
        pill.textContent = "미측정";
        continue;
      }
      const { text, tone } = formatGpioSlotSummary(entry);
      pill.className = `pill pill-${tone} mono`;
      pill.textContent = text;
    }
  }

  function renderGpioEvidenceReadouts(evidenceList) {
    const gpioEv = (evidenceList || []).find((e) => e.tool === "gpio.read_signals");
    if (!gpioEv || gpioEv.status !== "ok" || !gpioEv.data) return;
    const syntheticSlots = {};
    for (const name of GPIO_SLOT_NAMES) {
      if (
        gpioEv.data[`${name}_level`] === undefined &&
        gpioEv.data[`${name}_edges`] === undefined
      ) {
        continue;
      }
      syntheticSlots[name] = {
        level: gpioEv.data[`${name}_level`],
        edge_count: gpioEv.data[`${name}_edges`],
        freq_hz: gpioEv.data[`${name}_freq_hz`],
        stuck_low: gpioEv.data[`${name}_stuck_low`],
        stuck_high: gpioEv.data[`${name}_stuck_high`],
      };
    }
    if (Object.keys(syntheticSlots).length > 0) {
      renderGpioPreview({ slots: syntheticSlots });
    }
  }

  function updateGpioWiringHint(findings) {
    const hint = $("gpio-wiring-hint");
    if (!hint || state.profile !== "bench") return;

    document.querySelectorAll("[data-slot-row]").forEach((row) => {
      row.classList.remove("gpio-slot-recommended");
    });

    const codes = new Set((findings || []).map((f) => f.code));
    const hints = [];
    const recommendSlot = (slotName) => {
      const row = document.querySelector(`[data-slot-row="${slotName}"]`);
      if (row) row.classList.add("gpio-slot-recommended");
    };

    if (codes.has("FAN_FAULT_NO_ROTATION")) {
      hints.push("미회전 원인 분리: hall_pulse (핀 29 + GND 핀 30)");
      recommendSlot("hall_pulse");
    }
    if (codes.has("A_THERMAL_STATUS_MISSING")) {
      hints.push("보드 A 무응답 분리: board_a_heartbeat (핀 31 + GND 핀 30)");
      recommendSlot("board_a_heartbeat");
    }
    if (codes.has("BOARD_A_FAULT_TEMP_SENSOR")) {
      hints.push("BMP280 고장 확인: i2c_sda / i2c_scl (핀 32/33 + GND 핀 34)");
      recommendSlot("i2c_sda");
      recommendSlot("i2c_scl");
    }

    if (hints.length === 0) {
      hint.classList.add("hidden");
      hint.textContent = "";
      return;
    }
    hint.textContent = `권장 GPIO 배선: ${hints.join(" | ")}`;
    hint.classList.remove("hidden");
  }

  async function runGpioPreview({ silent = false } = {}) {
    if (!state.benchGpioAvailable || state.gpioPreviewInFlight) return;
    const selected = getSelectedGpioSlots();
    const statusEl = $("gpio-preview-status");
    if (selected.length === 0) {
      renderGpioPreview({ slots: {} });
      if (statusEl) {
        statusEl.textContent = "선택된 슬롯이 없습니다. 체크박스로 슬롯을 선택하세요.";
      }
      return;
    }
    state.gpioPreviewInFlight = true;
    if (!silent && $("gpio-preview-once-btn")) {
      $("gpio-preview-once-btn").disabled = true;
    }
    try {
      const qs = new URLSearchParams({
        slots: selected.join(","),
        window_ms: "500",
      });
      const payload = await fetchJson(`/bench/gpio/preview?${qs.toString()}`);
      renderGpioPreview(payload);
      if (statusEl) {
        statusEl.textContent = `최근 프리뷰 (${formatTime()}) · ${selected.join(", ")}`;
      }
    } catch (err) {
      if (statusEl) {
        statusEl.textContent = `프리뷰 실패: ${err.message}`;
      }
      if (!silent) {
        pushEvent("warning", `GPIO 프리뷰 실패: ${err.message}`);
      }
    } finally {
      state.gpioPreviewInFlight = false;
      if (!silent && $("gpio-preview-once-btn")) {
        $("gpio-preview-once-btn").disabled = !state.benchGpioAvailable;
      }
    }
  }

  function syncGpioPreviewTimer() {
    if (state.gpioPreviewTimerId !== null) {
      clearInterval(state.gpioPreviewTimerId);
      state.gpioPreviewTimerId = null;
    }
    const toggle = $("gpio-preview-toggle");
    if (!toggle || !toggle.checked || !state.benchGpioAvailable) return;
    runGpioPreview({ silent: true });
    state.gpioPreviewTimerId = setInterval(() => {
      const panel = $("bench-gpio-panel");
      if (panel && !panel.classList.contains("hidden") && panel.open) {
        runGpioPreview({ silent: true });
      }
    }, 1000);
  }

  function renderHeaderBadges(diag) {
    $("mode-badge").className = `pill ${state.mode === "live" ? "pill-ok" : "pill-warn"}`;
    $("mode-badge").textContent = `MODE: ${state.mode.toUpperCase()}`;

    const spec = (diag && diag.assessment_specification_id) || state.specId;
    $("spec-badge").className = "pill pill-muted";
    $("spec-badge").textContent = `SPEC: ${spec}`;

    const busEv = ((diag && diag.evidence) || []).find((e) => e.tool === "can.bus_state");
    if (busEv && busEv.data) {
      const rawState = busEv.data.can_state || busEv.data.state || "UNKNOWN";
      const ok = rawState === "ERROR-ACTIVE" || rawState === "active";
      const err = rawState === "BUS-OFF" || rawState === "bus_off";
      $("bus-badge").className = `pill ${ok ? "pill-ok" : err ? "pill-err" : "pill-warn"}`;
      $("bus-badge").textContent = `CAN (${busEv.target}): ${rawState}`;
    }
  }

  function renderAideTopology(diag) {
    const isAide = diag.assessment_specification_id === "aide-ecu-v1";
    $("aide-topology-section").classList.toggle("hidden", !isAide);
    $("trend-section").classList.toggle("hidden", !isAide);
    $("generic-evidence-section").classList.toggle("hidden", isAide);
    if (!isAide) {
      renderGenericEvidence(diag.evidence || []);
      return;
    }

    const byTarget = new Map((diag.evidence || []).map((e) => [e.target, e]));
    const bus = (diag.evidence || []).find((e) => e.tool === "can.bus_state");
    const cmd = byTarget.get("a_fan_cmd");
    const th = byTarget.get("a_thermal_status");
    const fan = byTarget.get("b_fan_status");
    const uart = (diag.evidence || []).find((e) => e.tool === "serial.read_can_diagnostics");

    const thData = (th && th.data) || {};
    const cmdData = (cmd && cmd.data) || {};
    const aStateInfo = A_STATE_MAP[thData.a_state] || { text: "미수신", tone: "muted" };
    $("board-a-state-pill").className = `pill pill-${aStateInfo.tone}`;
    $("board-a-state-pill").textContent = aStateInfo.text;

    if (thData.temp_valid === false) {
      $("board-a-temp").textContent = "무효 (0x7FFF)";
    } else if (typeof thData.temp_degc === "number") {
      $("board-a-temp").textContent = `${thData.temp_degc.toFixed(1)} °C`;
    } else {
      $("board-a-temp").textContent = "--.- °C";
    }

    const dutyTarget =
      typeof cmdData.duty_target === "number"
        ? cmdData.duty_target
        : typeof thData.duty_target === "number"
          ? thData.duty_target
          : null;
    $("board-a-duty").textContent = dutyTarget !== null ? `${dutyTarget}%` : "--%";
    $("board-a-duty-bar").style.width = `${dutyTarget !== null ? Math.min(100, Math.max(0, dutyTarget)) : 0}%`;

    const thStateInfo = THERMAL_STATE_MAP[thData.thermal_state] || { text: "-", tone: "muted" };
    $("board-a-thermal").className = `pill pill-${thStateInfo.tone}`;
    $("board-a-thermal").textContent = thStateInfo.text;

    const aFaultWrap = $("board-a-faults");
    aFaultWrap.replaceChildren();
    const flags = typeof thData.fault_flags === "number" ? thData.fault_flags : null;
    if (flags === null) {
      aFaultWrap.appendChild(makePill("-", "muted"));
    } else if (flags === 0) {
      aFaultWrap.appendChild(makePill("0x00 정상", "ok"));
    } else {
      for (const [mask, label, tone] of BOARD_A_FAULT_BITS) {
        if (flags & mask) aFaultWrap.appendChild(makePill(label, tone));
      }
    }

    const bData = (bus && bus.data) || {};
    const canState = bData.can_state || "UNKNOWN";
    $("can-adapter-pill").className = `pill ${
      canState === "ERROR-ACTIVE" ? "pill-ok" : canState === "BUS-OFF" ? "pill-err" : "pill-warn"
    }`;
    $("can-adapter-pill").textContent = `${bData.operstate || "-"} · ${canState}`;
    $("can-rx-pkts").textContent = bData.rx_packets ?? "-";
    $("can-tx-pkts").textContent = bData.tx_packets ?? "-";
    $("can-bus-err").textContent = bData.bus_errors ?? "-";
    $("can-rx-err").textContent = bData.rx_errors ?? "-";

    const tbody = $("can-streams-tbody");
    tbody.replaceChildren();
    const streamRows = [
      ["A_FAN_CMD", cmd],
      ["A_THERMAL", th],
      ["B_FAN_STAT", fan],
    ];
    for (const [label, ev] of streamRows) {
      const tr = document.createElement("tr");
      const d = (ev && ev.data) || {};
      const fresh = ev ? ev.freshness : "unknown";
      const valid = ev ? ev.validity : "unknown";
      let pillTone = "muted";
      let pillText = "MISSING";
      if ((d.frame_count_in_window || 0) > 0) {
        if (valid === "invalid") {
          pillTone = "err";
          pillText = "INVALID";
        } else if ((d.consecutive_frozen_count || 0) >= 3) {
          pillTone = "err";
          pillText = "FROZEN";
        } else if (fresh === "fresh") {
          pillTone = "ok";
          pillText = "FRESH";
        } else {
          pillTone = "warn";
          pillText = "STALE";
        }
      }
      const tdName = el("td", "mono", label);
      const tdId = el("td", "mono", d.can_id || "-");
      const tdState = document.createElement("td");
      tdState.appendChild(makePill(pillText, pillTone));
      const tdAge = el(
        "td",
        "mono",
        typeof d.age_ms === "number" ? `${Math.round(d.age_ms)} ms` : "-"
      );
      const tdAlive = el(
        "td",
        "mono",
        d.last_alive_counter !== undefined && d.last_alive_counter !== null
          ? String(d.last_alive_counter)
          : "-"
      );
      const tdGap = el(
        "td",
        "mono",
        `${d.sequence_gap_count ?? 0} / ${d.consecutive_frozen_count ?? 0}`
      );
      tr.append(tdName, tdId, tdState, tdAge, tdAlive, tdGap);
      tbody.appendChild(tr);
    }

    const fData = (fan && fan.data) || {};
    const fanStateInfo = FAN_STATE_MAP[fData.fan_state] || { text: "미수신", tone: "muted" };
    $("board-b-state-pill").className = `pill pill-${fanStateInfo.tone}`;
    $("board-b-state-pill").textContent = fanStateInfo.text;
    $("board-b-rpm").textContent =
      typeof fData.fan_rpm === "number" ? `${fData.fan_rpm.toLocaleString()} RPM` : "---- RPM";
    const dutyActual = typeof fData.duty_actual === "number" ? fData.duty_actual : null;
    $("board-b-duty").textContent = dutyActual !== null ? `${dutyActual}%` : "--%";
    $("board-b-duty-bar").style.width = `${dutyActual !== null ? Math.min(100, Math.max(0, dutyActual)) : 0}%`;

    const bFaultWrap = $("board-b-faults");
    bFaultWrap.replaceChildren();
    const fCode = typeof fData.fault_code === "number" ? fData.fault_code : null;
    if (fCode === null) {
      bFaultWrap.appendChild(makePill("-", "muted"));
    } else if (fCode === 0) {
      bFaultWrap.appendChild(makePill("0x00 NONE", "ok"));
    } else {
      const label = BOARD_B_FAULT_CODES[fCode] || `0x${fCode.toString(16).toUpperCase().padStart(2, "0")}`;
      bFaultWrap.appendChild(makePill(label, "err"));
    }

    if (uart && uart.data && Object.keys(uart.data).length > 0) {
      $("uart-summary-row").classList.remove("hidden");
      const ud = uart.data;
      $("uart-summary-text").textContent = `Δtxok=${ud.txok_delta ?? "-"} Δerrcb=${ud.errcb_delta ?? "-"} TEC=${ud.tec ?? "-"}`;
    } else {
      $("uart-summary-row").classList.add("hidden");
    }

    state.trend.push({
      temp: typeof thData.temp_degc === "number" ? thData.temp_degc : null,
      duty: dutyTarget,
      rpmScaled: typeof fData.fan_rpm === "number" ? fData.fan_rpm / 30.0 : null,
    });
    if (state.trend.length > MAX_TREND_POINTS) {
      state.trend.shift();
    }
    drawTrendChart();
  }

  function renderGenericEvidence(evidenceList) {
    const grid = $("generic-evidence-grid");
    $("evidence-count-badge").textContent = `${evidenceList.length}건`;
    grid.replaceChildren();

    for (const item of evidenceList) {
      const card = el("div", "ev-card");
      const head = el("div", "ev-card-head");
      head.append(
        el("span", "ev-card-title mono", `${item.tool} (${item.target})`),
        makePill(
          item.status,
          item.status === "ok" ? "ok" : item.status === "unavailable" ? "warn" : "err"
        )
      );
      const dl = el("dl", "ev-kv mono");
      const metaEntries = [
        ["source / freshness", `${item.source} / ${item.freshness}`],
        ["validity", item.validity],
      ];
      if (item.error) {
        const errText = typeof item.error === "object" ? item.error.code : String(item.error);
        metaEntries.push(["error", errText]);
      }
      for (const [k, v] of Object.entries(item.data || {})) {
        metaEntries.push([k, v === null ? "null" : String(v)]);
      }
      for (const [k, v] of metaEntries) {
        dl.append(el("dt", "", k), el("dd", "", v));
      }
      card.append(head, dl);
      grid.appendChild(card);
    }
  }

  function renderFindings(findings) {
    const list = $("findings-list");
    list.replaceChildren();
    const errCount = findings.filter((f) => f.severity === "error").length;
    const warnCount = findings.filter((f) => f.severity === "warning").length;

    const pill = $("findings-summary-pill");
    if (errCount > 0) {
      pill.className = "pill pill-err";
      pill.textContent = `ERROR ${errCount} · WARN ${warnCount}`;
    } else if (warnCount > 0) {
      pill.className = "pill pill-warn";
      pill.textContent = `WARNING ${warnCount}`;
    } else {
      pill.className = "pill pill-ok";
      pill.textContent = `정상 (${findings.length} info)`;
    }

    for (const f of findings) {
      const li = el("li", "finding-item");
      const tone = f.severity === "error" ? "err" : f.severity === "warning" ? "warn" : "ok";
      const body = el("div", "finding-body");
      body.append(el("span", "finding-code mono", f.code), el("span", "finding-msg", f.message));
      li.append(makePill(f.severity.toUpperCase(), tone), body);
      list.appendChild(li);
    }
  }

  function renderAiSection(diag, wasExplicitLlmCall) {
    if (!wasExplicitLlmCall && diag.llm_status === "disabled") {
      return;
    }
    const pill = $("ai-status-pill");
    const detail = $("ai-routing-detail");
    const routing = diag.llm_routing;
    const meta = diag.llm_metadata;

    if (diag.llm_status === "generated" && diag.explanation) {
      const isTemplate = routing && routing.backend === "template";
      pill.className = `pill ${isTemplate ? "pill-ok" : "pill-warn"}`;
      pill.textContent = routing ? `${routing.backend} (${routing.model})` : "generated";
      const inTok = meta && meta.input_tokens !== null ? meta.input_tokens : "-";
      const outTok = meta && meta.output_tokens !== null ? meta.output_tokens : "-";
      const reason = routing ? routing.reason : "-";
      detail.textContent = `사유: ${reason} | 토큰 in ${inTok} / out ${outTok}`;
      $("ai-hypothesis").textContent = diag.explanation.hypothesis;
      $("ai-next-check").textContent = diag.explanation.next_check;
      pushEvent(
        "info",
        `AI 분석 완료 — ${routing ? routing.backend : "llm"} (사유: ${reason}, in:${inTok}/out:${outTok})`
      );
    } else if (diag.llm_status === "unavailable") {
      pill.className = "pill pill-err";
      pill.textContent = "모델 응답 불가";
      detail.textContent = `오류: ${diag.llm_error || "unknown"} (결정적 판정은 그대로 유지됩니다)`;
      $("ai-hypothesis").textContent = "모델 설명을 생성하지 못했습니다. 좌측 결정적 판정을 확인하세요.";
      $("ai-next-check").textContent = "-";
      pushEvent("warning", `AI 설명 생성 실패 (${diag.llm_error || "unavailable"})`);
    }
  }

  function drawTrendChart() {
    const canvas = $("trend-canvas");
    if (!canvas || $("trend-section").classList.contains("hidden")) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const styles = getComputedStyle(document.documentElement);
    const gridColor = styles.getPropertyValue("--chart-grid").trim() || "#334155";
    const textColor = styles.getPropertyValue("--text-muted").trim() || "#94a3b8";
    const tempColor = styles.getPropertyValue("--chart-temp").trim() || "#f97316";
    const dutyColor = styles.getPropertyValue("--chart-duty").trim() || "#38bdf8";
    const rpmColor = styles.getPropertyValue("--chart-rpm").trim() || "#22c55e";

    const w = canvas.width;
    const h = canvas.height;
    const padL = 38;
    const padR = 14;
    const padT = 12;
    const padB = 22;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    ctx.clearRect(0, 0, w, h);
    ctx.strokeStyle = gridColor;
    ctx.fillStyle = textColor;
    ctx.font = "11px ui-monospace, monospace";
    ctx.lineWidth = 1;

    for (const val of [0, 25, 50, 75, 100]) {
      const y = padT + plotH - (val / 100) * plotH;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(String(val), 6, y + 4);
    }

    if (state.trend.length === 0) return;

    const plotSeries = (key, color) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.beginPath();
      let started = false;
      state.trend.forEach((pt, idx) => {
        const raw = pt[key];
        if (typeof raw !== "number" || Number.isNaN(raw)) {
          started = false;
          return;
        }
        const clamped = Math.max(-10, Math.min(110, raw));
        const x =
          padL +
          (state.trend.length === 1
            ? plotW
            : (idx / (MAX_TREND_POINTS - 1)) * plotW);
        const y = padT + plotH - (Math.max(0, Math.min(100, clamped)) / 100) * plotH;
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      });
      ctx.stroke();
    };

    plotSeries("temp", tempColor);
    plotSeries("duty", dutyColor);
    plotSeries("rpmScaled", rpmColor);
  }

  async function executeDiagnose({ useLlm = false, silentPoll = false } = {}) {
    if (state.requestInFlight) return;
    state.requestInFlight = true;
    if (!silentPoll) setButtonsBusy(true);

    try {
      const body = { use_llm: useLlm };
      if (state.mode === "fixture") {
        body.scenario = $("scenario-select").value || "bms_timeout";
      }
      if (state.benchGpioAvailable) {
        body.gpio_slots = getSelectedGpioSlots();
      }
      if (useLlm) {
        body.llm_target = $("llm-target-select").value || "auto";
      }
      const diag = await fetchJson("/diagnose", {
        method: "POST",
        body: JSON.stringify(body),
      });

      setAlert("");
      $("conn-dot").className = "status-dot ok";
      $("subtitle-meta").textContent = `마지막 갱신: ${formatTime(new Date(diag.timestamp))} · 프로필: ${diag.diagnostic_profile}`;
      if (state.hadConnectionError) {
        pushEvent("info", "서버 응답 복구됨");
        state.hadConnectionError = false;
      }

      renderHeaderBadges(diag);
      renderAideTopology(diag);
      renderFindings(diag.findings || []);
      updateGpioWiringHint(diag.findings || []);
      renderGpioEvidenceReadouts(diag.evidence || []);
      renderAiSection(diag, useLlm);
      $("raw-json-pre").textContent = JSON.stringify(diag, null, 2);
      recordTransitionsFromDiagnosis(diag);
    } catch (err) {
      $("conn-dot").className = "status-dot err";
      setAlert(`진단 요청 오류: ${err.message}`);
      if (!state.hadConnectionError || !silentPoll) {
        pushEvent("error", `진단 요청 실패: ${err.message}`);
      }
      state.hadConnectionError = true;
    } finally {
      state.requestInFlight = false;
      if (!silentPoll) setButtonsBusy(false);
    }
  }

  async function executeVerifyAll() {
    if (state.requestInFlight || state.mode !== "fixture") return;
    state.requestInFlight = true;
    setButtonsBusy(true);
    $("verify-results-wrap").classList.remove("hidden");
    const tbody = $("verify-tbody");
    tbody.replaceChildren();

    let passCount = 0;
    try {
      for (const sc of state.scenarios) {
        const res = await fetchJson("/verify", {
          method: "POST",
          body: JSON.stringify({ scenario: sc, use_llm: false }),
        });
        if (res.passed) passCount += 1;
        const tr = document.createElement("tr");
        const tdSc = el("td", "mono", sc);
        const tdPass = document.createElement("td");
        tdPass.appendChild(makePill(res.passed ? "PASS" : "FAIL", res.passed ? "ok" : "err"));
        const tdExp = el("td", "mono", (res.expected_finding_codes || []).join(", "));
        const tdAct = el("td", "mono", (res.actual_finding_codes || []).join(", "));
        tr.append(tdSc, tdPass, tdExp, tdAct);
        tbody.appendChild(tr);
      }
      $("verify-summary-text").textContent = `전체 ${state.scenarios.length}종 중 ${passCount}종 통과`;
      pushEvent(
        passCount === state.scenarios.length ? "info" : "error",
        `가상 회귀 검증(/verify) 완료: ${passCount}/${state.scenarios.length} PASS`
      );
    } catch (err) {
      setAlert(`회귀 검증 실패: ${err.message}`);
      pushEvent("error", `회귀 검증 오류: ${err.message}`);
    } finally {
      state.requestInFlight = false;
      setButtonsBusy(false);
    }
  }

  function syncPollTimer() {
    if (state.pollTimerId !== null) {
      clearInterval(state.pollTimerId);
      state.pollTimerId = null;
    }
    if (!$("auto-poll-toggle").checked) return;
    const intervalMs = Number($("poll-interval-select").value) || 1000;
    state.pollTimerId = setInterval(() => {
      executeDiagnose({ useLlm: false, silentPoll: true });
    }, intervalMs);
  }

  async function bootstrap() {
    initTheme();
    renderEventLog();

    $("theme-toggle").addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(next);
    });
    $("refresh-now-btn").addEventListener("click", () => executeDiagnose({ useLlm: false }));
    $("run-scenario-btn").addEventListener("click", () => executeDiagnose({ useLlm: false }));
    $("scenario-select").addEventListener("change", () => executeDiagnose({ useLlm: false }));
    $("verify-all-btn").addEventListener("click", executeVerifyAll);
    $("close-verify-btn").addEventListener("click", () =>
      $("verify-results-wrap").classList.add("hidden")
    );
    $("ai-analyze-btn").addEventListener("click", () => executeDiagnose({ useLlm: true }));
    $("auto-poll-toggle").addEventListener("change", syncPollTimer);
    $("poll-interval-select").addEventListener("change", syncPollTimer);

    $("log-filter-all").addEventListener("click", () => {
      state.logFilterWarnOnly = false;
      $("log-filter-all").classList.add("btn-active");
      $("log-filter-all").classList.remove("btn-ghost");
      $("log-filter-warn").classList.remove("btn-active");
      $("log-filter-warn").classList.add("btn-ghost");
      renderEventLog();
    });
    $("log-filter-warn").addEventListener("click", () => {
      state.logFilterWarnOnly = true;
      $("log-filter-warn").classList.add("btn-active");
      $("log-filter-warn").classList.remove("btn-ghost");
      $("log-filter-all").classList.remove("btn-active");
      $("log-filter-all").classList.add("btn-ghost");
      renderEventLog();
    });
    $("clear-log-btn").addEventListener("click", () => {
      state.events = [];
      renderEventLog();
    });

    const pwmConfirm = $("pwm-divider-confirm");
    const pwmCheckbox = $("gpio-slot-pwm_activity");
    if (pwmConfirm && pwmCheckbox) {
      pwmConfirm.addEventListener("change", () => {
        const allowPwm = pwmConfirm.checked && state.benchGpioAvailable;
        pwmCheckbox.disabled = !allowPwm;
        if (!allowPwm) {
          pwmCheckbox.checked = false;
        }
        updateGpioPanelBadge();
      });
    }
    document.querySelectorAll("[data-gpio-slot]").forEach((cb) => {
      cb.addEventListener("change", updateGpioPanelBadge);
    });
    if ($("gpio-preview-toggle")) {
      $("gpio-preview-toggle").addEventListener("change", syncGpioPreviewTimer);
    }
    if ($("gpio-preview-once-btn")) {
      $("gpio-preview-once-btn").addEventListener("click", () => runGpioPreview({ silent: false }));
    }
    if ($("gpio-diagnose-btn")) {
      $("gpio-diagnose-btn").addEventListener("click", () => executeDiagnose({ useLlm: false }));
    }

    try {
      const [health, caps, scResp] = await Promise.all([
        fetchJson("/health"),
        fetchJson("/capabilities"),
        fetchJson("/scenarios"),
      ]);
      state.mode = caps.mode || health.mode || "fixture";
      state.specId = caps.assessment_specification_id || "-";
      state.profile = caps.diagnostic_profile || "product";
      state.llmEnabled = Boolean(health.llm_enabled);
      state.benchGpioAvailable = Boolean(caps.bench_gpio_available);
      state.benchGpioDefaults = Array.isArray(caps.bench_gpio_slots_default)
        ? caps.bench_gpio_slots_default
        : [];
      state.scenarios = scResp.scenarios || [];

      const gpioPanel = $("bench-gpio-panel");
      if (gpioPanel) {
        const isBench = state.profile === "bench";
        gpioPanel.classList.toggle("hidden", !isBench);
        if (isBench) {
          if ($("gpio-fixture-note")) {
            $("gpio-fixture-note").classList.toggle("hidden", state.benchGpioAvailable);
          }
          if ($("gpio-preview-toggle")) {
            $("gpio-preview-toggle").disabled = !state.benchGpioAvailable;
          }
          if ($("gpio-preview-once-btn")) {
            $("gpio-preview-once-btn").disabled = !state.benchGpioAvailable;
          }
          if ($("gpio-diagnose-btn")) {
            $("gpio-diagnose-btn").disabled = !state.benchGpioAvailable;
          }
          if ($("pwm-divider-confirm")) {
            $("pwm-divider-confirm").disabled = !state.benchGpioAvailable;
          }
          document.querySelectorAll("[data-gpio-slot]").forEach((cb) => {
            const name = cb.dataset.gpioSlot;
            if (!state.benchGpioAvailable) {
              cb.disabled = true;
              cb.checked = false;
              return;
            }
            if (name === "pwm_activity") {
              cb.disabled = !(pwmConfirm && pwmConfirm.checked);
              cb.checked = false;
            } else {
              cb.disabled = false;
              cb.checked = state.benchGpioDefaults.includes(name);
            }
          });
          if (state.benchGpioDefaults.length > 0) {
            gpioPanel.open = true;
          }
          updateGpioPanelBadge();
        }
      }

      const select = $("scenario-select");
      select.replaceChildren();
      for (const sc of state.scenarios) {
        const opt = document.createElement("option");
        opt.value = sc;
        opt.textContent = SCENARIO_LABELS[sc] || sc;
        if (sc === "bms_timeout") opt.selected = true;
        select.appendChild(opt);
      }

      $("fixture-controls").classList.toggle("hidden", state.mode !== "fixture");
      $("ai-analyze-btn").disabled = !state.llmEnabled;
      if (!state.llmEnabled) {
        $("ai-status-pill").textContent = "LLM 비활성 (LLM_ENABLED=false)";
      }

      pushEvent("info", `콘솔 연결 완료 — 모드: ${state.mode} (${state.specId})`);

      if (state.mode === "live") {
        $("auto-poll-toggle").checked = true;
      }
      await executeDiagnose({ useLlm: false });
      syncPollTimer();
    } catch (err) {
      $("conn-dot").className = "status-dot err";
      setAlert(`초기화 실패: ${err.message}`);
      pushEvent("error", `초기화 실패: ${err.message}`);
    }
  }

  window.addEventListener("DOMContentLoaded", bootstrap);
})();
