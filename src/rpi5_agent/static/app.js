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
    0: { text: "0 · 정상 (NORMAL)", tone: "ok" },
    1: { text: "1 · 경고 (WARNING)", tone: "warn" },
    2: { text: "2 · 과온 (OVER_TEMP)", tone: "warn" },
    3: { text: "3 · 불명 (센서 무효)", tone: "err" },
  };

  const FAN_STATE_MAP = {
    0: { text: "0 · INIT", tone: "muted" },
    1: { text: "1 · STOP", tone: "muted" },
    2: { text: "2 · RUN", tone: "ok" },
    3: { text: "3 · FAULT", tone: "err" },
    4: { text: "4 · TEST", tone: "warn" },
    5: { text: "5 · FAILSAFE", tone: "err" },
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

  const BOARD_B_FAULT_BITS = [
    [0x01, "0x01 NO_ROTATION", "err"],
    [0x02, "0x02 RPM_DEVIATION", "err"],
    [0x04, "0x04 CMD_TIMEOUT", "err"],
    [0x08, "0x08 CAN_BUS_OFF", "err"],
  ];

  const GPIO_DIRECT_SLOT_NAMES = [
    "hall_pulse",
    "board_a_heartbeat",
    "i2c_sda",
    "i2c_scl",
    "pwm_activity",
  ];

  const GPIO_MUX_SLOT_META = {
    hall_pulse: {
      ch: 0,
      pins: "MUX C0 (자동 전환 · SIG GPIO22)",
      desc: "보드 B 홀 센서 PB6 (3.3V)",
    },
    board_a_heartbeat: {
      ch: 1,
      pins: "MUX C1 (자동 전환 · SIG GPIO22)",
      desc: "보드 A 생존 토글 핀 PA5 (3.3V)",
    },
    i2c_sda: {
      ch: 2,
      pins: "MUX C2 (자동 전환 · SIG GPIO22)",
      desc: "보드 A BMP280 SDA (3.3V)",
    },
    i2c_scl: {
      ch: 3,
      pins: "MUX C3 (자동 전환 · SIG GPIO22)",
      desc: "보드 A BMP280 SCL (3.3V)",
    },
    pwm_activity: {
      ch: 4,
      pins: "MUX C4 (자동 전환 · 5V→3.3V 분압 필수)",
      desc: "팬 PWM 구동 신호 PA8",
    },
    board_b_heartbeat: {
      ch: 5,
      pins: "MUX C5 · SIG GPIO22 (핀 15)",
      desc: "보드 B 생존 토글 핀 (MCU 정지 vs CAN 경로 분리)",
    },
    board_a_nrst: {
      ch: 6,
      pins: "MUX C6 · SIG GPIO22 (핀 15)",
      desc: "보드 A NRST (리셋 LOW 고착/반복 리셋 감시)",
    },
    board_b_nrst: {
      ch: 7,
      pins: "MUX C7 · SIG GPIO22 (핀 15)",
      desc: "보드 B NRST (리셋 LOW 고착/반복 리셋 감시)",
    },
    can_tx_a: {
      ch: 8,
      pins: "MUX C8 · SIG GPIO22 (핀 15)",
      desc: "보드 A MCU↔트랜시버 CAN TX 로직 신호",
    },
    can_rx_a: {
      ch: 9,
      pins: "MUX C9 · SIG GPIO22 (핀 15)",
      desc: "보드 A MCU↔트랜시버 CAN RX 로직 신호",
    },
    can_tx_b: {
      ch: 10,
      pins: "MUX C10 · SIG GPIO22 (핀 15)",
      desc: "보드 B MCU↔트랜시버 CAN TX 로직 신호",
    },
    can_rx_b: {
      ch: 11,
      pins: "MUX C11 · SIG GPIO22 (핀 15)",
      desc: "보드 B MCU↔트랜시버 CAN RX 로직 신호",
    },
    pwr_3v3_a_good: {
      ch: 12,
      pins: "MUX C12 · SIG GPIO22 (핀 15)",
      desc: "보드 A 3.3V 전원 레일 인가 여부",
    },
    pwr_3v3_b_good: {
      ch: 13,
      pins: "MUX C13 · SIG GPIO22 (핀 15)",
      desc: "보드 B 3.3V 전원 레일 인가 여부",
    },
    aux_0: {
      ch: 14,
      pins: "MUX C14 · SIG GPIO22 (핀 15)",
      desc: "예비 벤치 디지털 프로브 채널 0",
    },
    aux_1: {
      ch: 15,
      pins: "MUX C15 · SIG GPIO22 (핀 15)",
      desc: "예비 벤치 디지털 프로브 채널 1",
    },
  };

  const state = {
    mode: "fixture",
    specId: "-",
    profile: "product",
    llmEnabled: false,
    bFaultEncoding: "code",
    activeDiagEnabled: false,
    activeDiagProtocol: "single_frame_v1",
    activeDiagCanIds: null,
    activeDiagInFlight: false,
    benchGpioAvailable: false,
    benchGpioBackend: "direct",
    benchGpioSupportedSlots: [...GPIO_DIRECT_SLOT_NAMES],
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
            (key === "fan_state" && (val === 3 || val === 5)) ||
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

  function setupGpioBackendUi() {
    const backendBadge = $("gpio-backend-badge");
    const extraWrap = $("gpio-mux-extra-wrap");
    const extraList = $("gpio-mux-extra-list");
    const isMux = state.benchGpioBackend === "cd74hc4067";

    if (backendBadge) {
      backendBadge.className = `pill mono ${isMux ? "pill-ok" : "pill-muted"}`;
      backendBadge.textContent = isMux ? "CD74HC4067 · 16CH MUX" : "DIRECT · 5CH";
    }
    if (!extraWrap || !extraList) return;

    extraList.replaceChildren();
    extraWrap.classList.toggle("hidden", !isMux);
    if (!isMux) {
      return;
    }

    document.querySelectorAll("[data-slot-pins]").forEach((pinEl) => {
      const slot = pinEl.dataset.slotPins;
      const meta = slot ? GPIO_MUX_SLOT_META[slot] : null;
      if (meta) {
        pinEl.textContent = meta.pins;
      }
    });

    const extraSlots = state.benchGpioSupportedSlots.filter(
      (name) => !GPIO_DIRECT_SLOT_NAMES.includes(name)
    );
    for (const name of extraSlots) {
      const meta = GPIO_MUX_SLOT_META[name] || {
        ch: "?",
        pins: "MUX 확장 채널",
        desc: "벤치 디지털 프로브 확장 슬롯",
      };
      const row = el("div", "gpio-slot-row");
      row.dataset.slotRow = name;

      const label = document.createElement("label");
      label.className = "gpio-slot-check";
      label.htmlFor = `gpio-slot-${name}`;

      const cb = document.createElement("input");
      cb.id = `gpio-slot-${name}`;
      cb.type = "checkbox";
      cb.dataset.gpioSlot = name;
      cb.addEventListener("change", updateGpioPanelBadge);

      const metaDiv = el("div", "gpio-slot-meta");
      metaDiv.append(
        el("span", "gpio-slot-name mono", name),
        el("span", "gpio-slot-pins mono", meta.pins),
        el("span", "gpio-slot-desc", meta.desc)
      );
      label.append(cb, metaDiv);

      const readout = el("span", "pill pill-muted mono", "미측정");
      readout.id = `gpio-readout-${name}`;
      row.append(label, readout);
      extraList.appendChild(row);
    }
  }

  function renderGpioPreview(payload) {
    const slots = (payload && payload.slots) || {};
    for (const name of state.benchGpioSupportedSlots) {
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
    for (const name of state.benchGpioSupportedSlots) {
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
    const isMux = state.benchGpioBackend === "cd74hc4067";
    const recommendSlot = (slotName) => {
      const row = document.querySelector(`[data-slot-row="${slotName}"]`);
      if (row) row.classList.add("gpio-slot-recommended");
    };

    if (codes.has("FAN_FAULT_NO_ROTATION")) {
      hints.push(
        isMux
          ? "미회전 원인 분리: hall_pulse (MUX C0 자동 전환)"
          : "미회전 원인 분리: hall_pulse (핀 29 + GND 핀 30)"
      );
      recommendSlot("hall_pulse");
    }
    if (codes.has("A_THERMAL_STATUS_MISSING")) {
      hints.push(
        isMux
          ? "보드 A 무응답 분리: board_a_heartbeat (MUX C1 자동 전환)"
          : "보드 A 무응답 분리: board_a_heartbeat (핀 31 + GND 핀 30)"
      );
      recommendSlot("board_a_heartbeat");
    }
    if (codes.has("BOARD_A_FAULT_TEMP_SENSOR")) {
      hints.push(
        isMux
          ? "BMP280 고장 확인: i2c_sda / i2c_scl (MUX C2/C3 자동 전환)"
          : "BMP280 고장 확인: i2c_sda / i2c_scl (핀 32/33 + GND 핀 34)"
      );
      recommendSlot("i2c_sda");
      recommendSlot("i2c_scl");
    }
    if (isMux && codes.has("B_FAN_STATUS_MISSING")) {
      hints.push("보드 B 무응답 분리: board_b_heartbeat (MUX C5 자동 전환)");
      recommendSlot("board_b_heartbeat");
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
        const perSlot =
          typeof payload.per_slot_window_ms === "number"
            ? ` · 채널당 ${payload.per_slot_window_ms}ms`
            : "";
        statusEl.textContent = `최근 프리뷰 (${formatTime()}${perSlot}) · ${selected.join(", ")}`;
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

    if ($("board-b-vs")) {
      if (fData.vs_valid === false) {
        $("board-b-vs").textContent = "무효 (0xFFFF)";
      } else if (typeof fData.vs_mv === "number") {
        $("board-b-vs").textContent = `${(fData.vs_mv / 1000).toFixed(2)} V (${fData.vs_mv} mV)`;
      } else {
        $("board-b-vs").textContent = "--";
      }
    }

    const bFaultWrap = $("board-b-faults");
    bFaultWrap.replaceChildren();
    const fCode = typeof fData.fault_code === "number" ? fData.fault_code : null;
    if (fCode === null) {
      bFaultWrap.appendChild(makePill("-", "muted"));
    } else if (fCode === 0) {
      bFaultWrap.appendChild(makePill("0x00 NONE", "ok"));
    } else if (state.bFaultEncoding === "bitmask") {
      let matched = false;
      for (const [mask, label, tone] of BOARD_B_FAULT_BITS) {
        if (fCode & mask) {
          bFaultWrap.appendChild(makePill(label, tone));
          matched = true;
        }
      }
      if ((fCode & ~0x0f) !== 0 || !matched) {
        bFaultWrap.appendChild(
          makePill(`0x${fCode.toString(16).toUpperCase().padStart(2, "0")} UNKNOWN`, "err"),
        );
      }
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

  function renderManualReferences(refs) {
    const box = $("ai-manual-refs-box");
    const list = $("ai-manual-refs-list");
    if (!box || !list) return;
    list.replaceChildren();
    if (!Array.isArray(refs) || refs.length === 0) {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    for (const ref of refs) {
      const card = el("div", "manual-ref-card");
      const head = el("div", "manual-ref-head");
      head.append(el("span", "manual-ref-board", ref.board || "-"));
      if (ref.source) {
        head.append(makePill(`참고: ${ref.source}`, "muted"));
      }
      card.appendChild(head);
      if (Array.isArray(ref.pins) && ref.pins.length > 0) {
        const pinsRow = el("div", "manual-ref-pins");
        for (const pin of ref.pins) {
          pinsRow.appendChild(el("span", "pin-chip mono", pin));
        }
        card.appendChild(pinsRow);
      }
      if (ref.expected) {
        card.appendChild(el("p", "manual-ref-expected", `정상 기준: ${ref.expected}`));
      }
      if (Array.isArray(ref.check_steps) && ref.check_steps.length > 0) {
        const ul = el("ul", "manual-ref-steps");
        for (const step of ref.check_steps) {
          ul.appendChild(el("li", "", step));
        }
        card.appendChild(ul);
      }
      list.appendChild(card);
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
      const backendLabel =
        routing && routing.backend === "pamout" ? "external" : routing ? routing.backend : null;
      const isTemplate = backendLabel === "template";
      pill.className = `pill ${isTemplate ? "pill-ok" : "pill-warn"}`;
      pill.textContent = routing ? `${backendLabel} (${routing.model})` : "generated";
      const inTok = meta && meta.input_tokens !== null ? meta.input_tokens : "-";
      const outTok = meta && meta.output_tokens !== null ? meta.output_tokens : "-";
      const reason = routing ? routing.reason : "-";
      detail.textContent = `사유: ${reason} | 토큰 in ${inTok} / out ${outTok}`;
      $("ai-hypothesis").textContent = diag.explanation.hypothesis;
      $("ai-next-check").textContent = diag.explanation.next_check;
      pushEvent(
        "info",
        `AI 분석 완료 — ${backendLabel || "llm"} (사유: ${reason}, in:${inTok}/out:${outTok})`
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
    if (state.requestInFlight || state.activeDiagInFlight) return;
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
      renderManualReferences(diag.manual_references || []);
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

  const ACTIVE_DIAG_ITEMS = ["identity_boot", "can_health", "fan_hw_selfcheck"];

  function setActiveDiagBusy(busy) {
    const canRun =
      state.mode === "live" &&
      state.activeDiagEnabled &&
      state.activeDiagProtocol === "single_frame_v1";
    const disabled = busy || !canRun;
    if ($("active-diag-target")) $("active-diag-target").disabled = disabled;
    if ($("active-diag-btn-all")) $("active-diag-btn-all").disabled = disabled;
    document.querySelectorAll("[data-active-item]").forEach((btn) => {
      btn.disabled = disabled;
    });
  }

  function formatActiveDiagRows(item, data) {
    if (!data || Object.keys(data).length === 0) return [];
    const hexByte = (v) =>
      typeof v === "number" ? `0x${v.toString(16).toUpperCase().padStart(2, "0")}` : "-";
    if (item === "identity_boot") {
      const fw =
        typeof data.fw_build_tag === "number"
          ? `${data.fw_build_tag} (0x${data.fw_build_tag.toString(16).toUpperCase().padStart(4, "0")})`
          : "-";
      return [
        ["boot_counter", data.boot_counter ?? "-"],
        ["reset_reason", hexByte(data.reset_reason_flags)],
        ["fw_build_tag", fw],
        ["capabilities", hexByte(data.capabilities)],
      ];
    }
    if (item === "can_health") {
      return [
        ["TEC / REC", `${data.tec ?? "-"} / ${data.rec ?? "-"}`],
        ["lec_last", data.lec_last ?? "-"],
        ["tx_err_cnt_sat", data.tx_err_cnt_sat ?? "-"],
        ["last_cmd_age", typeof data.last_cmd_age_ms === "number" ? `${data.last_cmd_age_ms} ms` : "-"],
      ];
    }
    return [
      ["diag_result", data.diag_result ?? "-"],
      ["target_duty", data.target_rpm_or_duty ?? "-"],
      ["measured_rpm", typeof data.measured_rpm === "number" ? `${data.measured_rpm.toLocaleString()} RPM` : "-"],
      [
        "hall / driver",
        `${data.hall_pulse_ok === true ? "OK" : data.hall_pulse_ok === false ? "NO" : "-"} / ${data.driver_enable === true ? "ON" : data.driver_enable === false ? "OFF" : "-"}`,
      ],
    ];
  }

  function renderActiveDiagResult(item, resp) {
    const pill = $(`ad-pill-${item}`);
    const body = $(`ad-body-${item}`);
    const findingEl = $(`ad-finding-${item}`);
    if (!pill || !body || !findingEl) return;

    const tr = resp && resp.tool_result ? resp.tool_result : {};
    const firstFinding =
      resp && Array.isArray(resp.findings) && resp.findings.length > 0 ? resp.findings[0] : null;

    let tone = "muted";
    let label = tr.status || "error";
    if (tr.status === "ok") {
      if (firstFinding && firstFinding.severity === "error") {
        tone = "err";
      } else if (firstFinding && firstFinding.severity === "warning") {
        tone = "warn";
      } else if (tr.data && tr.data.diag_result === "fault") {
        tone = "warn";
      } else {
        tone = "ok";
      }
      label = tr.data && tr.data.diag_result === "fault" ? "FAULT" : "OK";
    } else if (tr.status === "timeout") {
      tone = "warn";
      label = "TIMEOUT";
    } else if (tr.status === "unsupported") {
      tone = "muted";
      label = "UNSUPPORTED";
    } else {
      tone = "err";
      label = (tr.status || "ERR").toUpperCase();
    }

    pill.className = `pill pill-${tone}`;
    pill.textContent = label;

    const rows = formatActiveDiagRows(item, tr.data);
    body.replaceChildren();
    if (rows.length > 0) {
      for (const [k, v] of rows) {
        const row = el("div", "active-diag-kv-row");
        row.appendChild(el("span", "", k));
        row.appendChild(el("span", "active-diag-kv-val", v));
        body.appendChild(row);
      }
    } else {
      const errCode = tr.error && tr.error.code ? tr.error.code : tr.status || "응답 없음";
      body.textContent = `상태: ${errCode}`;
    }

    findingEl.textContent = firstFinding
      ? `[${firstFinding.code}] ${firstFinding.message}`
      : `조회 시각: ${formatTime()}`;
  }

  async function queryOneActiveDiagItem(item, target) {
    const resp = await fetchJson("/diag/active", {
      method: "POST",
      body: JSON.stringify({ target, diag_item: item }),
    });
    renderActiveDiagResult(item, resp);
    const firstFinding =
      resp.findings && resp.findings.length > 0 ? resp.findings[0] : null;
    const evLevel =
      firstFinding && firstFinding.severity === "error"
        ? "error"
        : firstFinding && firstFinding.severity === "warning"
          ? "warning"
          : resp.tool_result && resp.tool_result.status !== "ok"
            ? "warning"
            : "info";
    const summary = firstFinding
      ? `${firstFinding.code} (${firstFinding.message})`
      : `${resp.tool_result ? resp.tool_result.status : "done"}`;
    pushEvent(evLevel, `능동 진단 [${target}/${item}]: ${summary}`);
  }

  async function runActiveDiag(items) {
    if (state.requestInFlight || state.activeDiagInFlight) {
      setAlert("다른 진단 요청이 진행 중입니다. 잠시 후 다시 시도하세요.");
      return;
    }
    const target = $("active-diag-target") ? $("active-diag-target").value : "board_b";
    state.activeDiagInFlight = true;
    setActiveDiagBusy(true);
    try {
      setAlert("");
      for (const item of items) {
        const pill = $(`ad-pill-${item}`);
        if (pill) {
          pill.className = "pill pill-muted";
          pill.textContent = "조회 중";
        }
        await queryOneActiveDiagItem(item, target);
      }
    } catch (err) {
      setAlert(`능동 진단 오류: ${err.message}`);
      pushEvent("error", `능동 진단 실패: ${err.message}`);
    } finally {
      state.activeDiagInFlight = false;
      setActiveDiagBusy(false);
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
      state.bFaultEncoding = caps.aide_b_fault_encoding || "code";
      state.activeDiagEnabled = Boolean(caps.active_diag_enabled);
      state.activeDiagProtocol = caps.active_diag_protocol || "single_frame_v1";
      state.activeDiagCanIds = caps.active_diag_can_ids || null;
      state.benchGpioAvailable = Boolean(caps.bench_gpio_available);
      state.benchGpioBackend = caps.bench_gpio_backend || "direct";
      state.benchGpioSupportedSlots =
        Array.isArray(caps.bench_gpio_supported_slots) && caps.bench_gpio_supported_slots.length > 0
          ? caps.bench_gpio_supported_slots
          : [...GPIO_DIRECT_SLOT_NAMES];
      state.benchGpioDefaults = Array.isArray(caps.bench_gpio_slots_default)
        ? caps.bench_gpio_slots_default
        : [];
      state.scenarios = scResp.scenarios || [];

      const gpioPanel = $("bench-gpio-panel");
      if (gpioPanel) {
        const isBench = state.profile === "bench";
        gpioPanel.classList.toggle("hidden", !isBench);
        if (isBench) {
          setupGpioBackendUi();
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

      if ($("active-diag-can-meta") && state.activeDiagCanIds) {
        const aIds = state.activeDiagCanIds.board_a || { tx: "0x680", rx: "0x600" };
        const bIds = state.activeDiagCanIds.board_b || { tx: "0x681", rx: "0x640" };
        $("active-diag-can-meta").textContent =
          `온디맨드 8B 단일 프레임 (${state.activeDiagProtocol}) · 보드 A ${aIds.tx}→${aIds.rx} · 보드 B ${bIds.tx}→${bIds.rx}`;
        const sel = $("active-diag-target");
        if (sel && sel.options.length >= 2) {
          sel.options[0].textContent = `보드 B (${bIds.tx} → ${bIds.rx})`;
          sel.options[1].textContent = `보드 A (${aIds.tx} → ${aIds.rx})`;
        }
      }
      if ($("active-diag-status-pill")) {
        const adPill = $("active-diag-status-pill");
        if (state.mode !== "live") {
          adPill.className = "pill pill-muted";
          adPill.textContent = "fixture 모드 비활성";
        } else if (!state.activeDiagEnabled) {
          adPill.className = "pill pill-muted";
          adPill.textContent = "비활성 (ACTIVE_DIAG_ENABLED=false)";
        } else if (state.activeDiagProtocol !== "single_frame_v1") {
          adPill.className = "pill pill-warn";
          adPill.textContent = `미지원 (${state.activeDiagProtocol})`;
        } else {
          adPill.className = "pill pill-ok";
          adPill.textContent = "활성 · single_frame_v1";
        }
      }
      setActiveDiagBusy(false);
      document.querySelectorAll("[data-active-item]").forEach((btn) => {
        btn.addEventListener("click", () => runActiveDiag([btn.dataset.activeItem]));
      });
      if ($("active-diag-btn-all")) {
        $("active-diag-btn-all").addEventListener("click", () => runActiveDiag(ACTIVE_DIAG_ITEMS));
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
