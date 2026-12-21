(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const all = (selector) => document.querySelectorAll(selector);
  const text = (id, value) => { $(id).textContent = value; };
  function el(tag, value, css = "") {
    const node = document.createElement(tag);
    node.textContent = value;
    node.className = css;
    return node;
  }
  function svg(parent, tag, attrs, label = "") {
    const node = document.createElementNS($("pi-board").namespaceURI, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (label !== "") node.textContent = label;
    parent.append(node);
    return node;
  }
  function note(id, value) {
    text(id, value);
    $(id).hidden = !value;
  }
  function list(items, css) {
    const ul = el("ul", "", css);
    for (const item of items) ul.append(el("li", item));
    return ul;
  }
  function read(key) {
    try { return localStorage.getItem(key); } catch { return null; }
  }
  function save(key, value) {
    try { localStorage.setItem(key, value); } catch { /* Keep this tab usable without storage. */ }
  }
  function theme(name) {
    document.documentElement.dataset.theme = name;
    const label = name === "dark" ? "라이트 테마" : "다크 테마";
    $("theme-toggle").title = label;
    $("theme-toggle").setAttribute("aria-label", label);
    save("rpi5_agent_theme", name);
  }
  const saved = read("rpi5_agent_theme");
  theme(["dark", "light"].includes(saved) ? saved :
    (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark"));
  $("theme-toggle").onclick = () => theme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");

  const pad = (n) => String(n).padStart(2, "0");
  function date(at, full = false) {
    if (!at) return "";
    const d = new Date(at);
    return (full ? d.getFullYear() + "-" : "") + pad(d.getMonth() + 1) + "-" +
      pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
  const unknown = "확인 못 함";
  const modeNames = { cli: "CLI 진단", jig: "지그 점검", pins: "Pi 핀 진단", info: "기본 정보 확인" };
  const statusNames = { ok: "정상", fault: "고장", suspect: "의심", unknown: "미진단", na: "대상 아님" };
  const symbols = { ok: "✓", fault: "✕", suspect: "!", unknown: "?", na: "·" };
  const order = ["fault", "suspect", "unknown", "ok"];
  const colors = { ok: "ok", fault: "err", suspect: "warn", unknown: "muted", na: "muted" };
  const badge = (status) => el("span", symbols[status] + " " + statusNames[status], "pill pill-" + colors[status]);
  const fake = () => state.runner === "fake";
  const deviceName = () => state.devices.find((item) => item.id === state.device).label;
  const duration = (mode) => fake() ? "예시 3–5초" : mode === "cli" ? "약 10초" : "약 30초";
  let state, screen, step, selectedPin, pinButton, lastSnapshot;
  let sending = false;

  async function api(path, body) {
    let response;
    try {
      response = await fetch("/pin-diag/" + path, body ? {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      } : { cache: "no-store" });
    } catch {
      throw new Error("서버에 연결하지 못했습니다. 잠시 후 다시 시도하세요.");
    }
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      throw new Error(typeof data?.detail === "string" ? data.detail : "서버 응답을 확인할 수 없습니다.");
    }
    return data;
  }

  function power(info) {
    if (info?.throttled == null || !Number.isFinite(Number(info.throttled))) return ["전원 미확인", "muted"];
    const flags = Number(info.throttled);
    if (flags & 1) return ["저전압", "warning"];
    if (flags & 65536) return ["저전압 기록", "warning"];
    return ["전원 정상", "good"];
  }
  function showInfo() {
    const info = state.info || {};
    const [label, css] = power(info);
    text("power", label);
    $("power").className = css;
    text("board-model", info.model || deviceName());
    text("info-at", info.at ? (state.connected === false ? "연결 전 마지막 정보 · " : "확인 · ") +
      date(info.at, true) : "아직 읽은 정보가 없습니다.");
    const withUnit = (value, unit) => value == null ? unknown : value.toLocaleString("ko-KR") + unit;
    const enabled = (value) => value == null ? unknown : value ? "켜짐" : "꺼짐";
    const hours = Math.floor(info.uptime_s / 3600);
    const minutes = Math.floor(info.uptime_s % 3600 / 60);
    function rows(id, data) {
      $(id).replaceChildren();
      for (const [name, value] of Object.entries(data)) {
        const item = el("dd", value || unknown);
        if (id === "packages" && value) {
          item.title = value;
          item.textContent = value.replace(/^\d+:/, "").split(/[-+~]/, 1)[0];
        }
        $(id).append(el("dt", name), item);
      }
    }
    rows("system-info", {
      "모델": info.model, "운영체제": info.os, "커널(운영체제 핵심)": info.kernel,
      "CPU(중앙 처리 장치)": [info.cpu, info.arch].filter(Boolean).join(" · "),
      "코어 수 · 현재 속도": [withUnit(info.cores, "개"), withUnit(info.clock_mhz, " MHz")].join(" · "),
      "메모리 전체 · 여유": [info.memory_mb, info.available_mb].map(v => withUnit(v, " MB")).join(" · "),
      "저장공간 전체 · 사용": [info.storage_gb, info.used_gb].map(v => withUnit(v, " GB")).join(" · "),
      "CPU 온도": withUnit(info.temp_c, " °C"), "전원": label,
      "가동 시간": info.uptime_s == null ? unknown : hours + "시간 " + minutes + "분",
      "I²C(두 선 통신)": enabled(info.i2c), "SPI(고속 통신)": enabled(info.spi),
      "UART(직렬 통신)": enabled(info.uart), "파이썬 버전": info.python,
    });
    text("package-count", "전체 패키지 " + withUnit(info.package_count, "개"));
    rows("packages", info.packages || {});
    if (!$("packages").childElementCount) $("packages").append(el("dt", unknown));
  }

  // Viewed from above, with the network and USB ports on the right.
  // Pin 1 is the leftmost contact of the inner (odd-numbered) row.
  function drawBoard() {
    const root = $("pi-board");
    const five = /Pi 5/.test(state.info?.model || deviceName());
    root.replaceChildren();
    root.setAttribute("aria-label", (five ? "Pi 5" : "Pi 3B+") +
      " 보드 윗면. 핀 줄의 왼쪽 아래가 1번입니다.");
    const defs = svg(root, "defs", {});
    for (const [id, stops] of [
      ["pcb", ["#19876b", "#116951", "#0a523f"]],
      ["steel", ["#9faeb9", "#eef4f7", "#b5c2ca", "#7c8b9b"]],
    ]) {
      const grad = svg(defs, "linearGradient", { id, x2: "75%", y2: "100%" });
      stops.forEach((color, i) => svg(grad, "stop", {
        offset: i / (stops.length - 1), "stop-color": color,
      }));
    }
    const box = (x, y, width, height, fill, rx = 2, stroke = "none") =>
      svg(root, "rect", { x, y, width, height, rx, fill, stroke });
    const dot = (cx, cy, r, fill) => svg(root, "circle", { cx, cy, r, fill });
    const label = (x, y, value, size = 10, fill = "#e3fff6") =>
      svg(root, "text", { x, y, fill, "font-size": size }, value);
    const dark = "#13262b", metal = "url(#steel)", gold = "#e9c369";
    box(20, 12, 457, 299, "url(#pcb)", 17, "#54ab89");
    for (const x of [40, 350]) for (const y of [32, 292]) {
      dot(x, y, 12, gold);
      dot(x, y, 8.5, "var(--bg)");
    }
    for (let i = 0; i < 14; i++) {
      svg(root, "path", {
        d: "M" + (112 + i * 5) + " 45v29l52 52v60l60 60h136",
        transform: "translate(0 " + (-i * 3) + ")",
        fill: "none", stroke: "#6ee9b4", opacity: 0.25,
      });
    }
    const chips = five ? [[101, 132, 74], [239, 116, 63], [154, 70, 47], [263, 65, 30]] :
      [[89, 118, 74], [239, 119, 57], [189, 69, 34], [286, 75, 28]];
    for (const [x, y, size] of chips) {
      box(x - 3, y - 3, size + 6, size + 6, "#0d473e", 4, "#69b39b");
      box(x, y, size, size, "#17272b", 3);
      box(x + 6, y + 6, size - 12, size - 12, size === 74 ? metal : "#243137");
      dot(x + 9, y + 9, 2, "#778589");
    }
    label(chips[0][0] + 26, chips[0][1] + 41, "CPU", 12, "#38545d");
    if (five) label(168, 97, "RAM");
    label(252, 151, five ? "RP1" : "USB");
    box(66, 17, 264, 31, dark, 3);
    state.pins.forEach(({ number, status }) => {
      const x = 74 + Math.floor((number - 1) / 2) * 13.1;
      const y = number % 2 ? 39 : 26;
      const color = { ok: "#4ade80", fault: "#ff6464", suspect: "#fbbf24", unknown: "#728094", na: gold }[status];
      dot(x, y, 5.9, color);
      if (status !== "na") label(x - 3.1, y + 3.2, symbols[status], 10, "#07101c");
    });
    svg(root, "path", { d: "M74 50l-6 9h12z", fill: "#f8df95" });
    label(63, 73, "1번", 12, "#f8df95");
    label(104, 65, "GPIO", 11);
    for (const [x, y, col, rows] of [[53, 94, 3, 5], [183, 127, 4, 6],
      [308, 121, 5, 7], [95, 214, 8, 3], [325, 62, 3, 3]]) {
      for (let i = 0; i < col; i++) for (let j = 0; j < rows; j++) {
        if ((i + j) % 5 !== 1) box(x + i * 9, y + j * 7, 6, 3, (i + j) % 2 ? "#96b4a4" : "#e5c997", 0.6);
      }
    }
    box(38, 180, 26, 72, five ? dark : metal, 3);
    if (five) {
      for (const x of [263, 308]) {
        box(x, 205, 23, 68, "#f7f2e4");
        box(x + 4, 206, 5, 66, "#222d39");
      }
      box(14, 225, 15, 26, metal);
    } else {
      box(192, 204, 76, 14, "#f6f3e6");
      box(300, 215, 28, 72, dark);
      box(296, 272, 36, 46, dark, 6);
    }
    for (const [x, width] of five ? [[65, 46], [145, 33], [207, 33]] : [[64, 40], [171, 80]]) {
      box(x, 279, width, 37, metal, 3, "#83929c");
      box(x + 3, 310, width - 6, 4, dark);
    }
    label(65, 273, five ? "USB-C" : "PWR");
    label(five ? 165 : 197, 273, "HDMI");
    for (const y of [26, 125, 224]) {
      const ethernet = y === 224;
      const x = ethernet ? 370 : 397;
      box(x - 4, y + 5, 490 - x, 74, "#0b483a");
      box(x, y, 488 - x, 74, metal, 4, "#8497a3");
      box(477, y + 4, 9, 66, dark);
      for (const off of [12, 54]) box(x + 30, y + off, 16, 7, "#8998a7");
      if (!ethernet) box(479, y + 9, 5, 56, five && y === 125 ? "#2390da" : "#576779");
      label(x + 10, y + 41, ethernet ? "LAN" : "USB", 12, "#425465");
    }
    label(89, 92, five ? "Pi 5" : "Pi 3B+", 16);
  }

  function countBar(pins) {
    const row = el("div", "", "counts");
    for (const status of ["ok", "fault", "suspect", "unknown"]) {
      const cell = el("span", symbols[status] + " " + statusNames[status]);
      cell.dataset.status = status;
      cell.append(el("strong", pins.filter(pin => pin.status === status).length));
      row.append(cell);
    }
    return row;
  }
  function header(target, pins) {
    const head = el("div", "", "panel-header");
    head.append(el("h2", "40핀 헤더"), el("span", "번호를 눌러 근거 보기", "panel-sub"));
    const grid = el("div", "", "pin-grid");
    pins.forEach(({ number, name, status, at }) => {
      const button = el("button", "", "pin");
      button.dataset.pin = number;
      button.dataset.status = status;
      const label = [number + "번", name, statusNames[status], date(at, true)].join(" ");
      button.title = label;
      button.setAttribute("aria-label", label);
      button.setAttribute("aria-pressed", String(selectedPin === number));
      button.append(el("b", number), el("span", name), el("i", symbols[status]), el("time", date(at).slice(0, 5)));
      button.onclick = () => openPin(number, button);
      grid.append(button);
    });
    target.replaceChildren(head, grid, el("p",
      "GPIO는 신호 핀입니다. 전원과 GND(접지)는 검사하지 않습니다.", "pin-hint"));
  }
  function closePin() {
    $("pin-card").hidden = true;
    pinButton?.setAttribute("aria-pressed", "false");
    selectedPin = pinButton = null;
    context();
  }
  function openPin(number, button) {
    if (selectedPin === number && pinButton === button) return closePin();
    pinButton?.setAttribute("aria-pressed", "false");
    pinButton = button;
    selectedPin = number;
    button?.setAttribute("aria-pressed", "true");
    const pin = state.pins.find(p => p.number === number);
    text("pin-title", number + "번 · " + pin.name);
    const body = $("pin-detail");
    body.replaceChildren();
    if (pin.status === "na") body.append(el("p", pin.reason));
    else for (const [method, name] of [["cli", "CLI 진단"], ["jig", "지그 진단"]]) {
      const result = pin[method];
      const row = el("div");
      const title = el("div", "", "pin-heading");
      title.append(el("strong", name), badge(result?.status || "unknown"), el("time", date(result?.at, true)));
      row.append(title);
      if (result) row.append(el("p", result.reason), list(result.evidence));
      body.append(row);
    }
    $("pin-card").hidden = false;
    $("pin-close").focus({ preventScroll: true });
    context();
  }
  $("pin-close").onclick = () => {
    pinButton?.focus({ preventScroll: true });
    closePin();
  };

  function results(method) {
    const cli = method === "cli";
    const target = $(cli ? "cli-results" : "pins-results");
    const run = cli ? state.cli : state.pin_result;
    target.hidden = !run;
    if (!run) return;
    const pins = state.pins.map(pin => {
      if (pin.status === "na") return pin;
      return { ...pin, ...(pin[method] || {
        status: "unknown", at: null, reason: "이 검사에서 확인하지 않은 핀입니다.", evidence: [],
      }) };
    });
    const map = el("div", "", "panel");
    header(map, pins);
    const report = el("div", "", "panel");
    const heading = el("div", "", "panel-header");
    heading.append(el("h2", cli ? "CLI 진단 결과" : "Pi 핀 판정 결과"), el("time", date(run.at), "panel-sub"));
    report.append(heading);
    if (cli && run.header_detected) {
      report.append(el("p", "지그가 연결돼 있어 '지그가 꽂혀 있음'으로 검사했습니다.", "warning"));
    } else if (cli) report.append(el("p", "진단할 때 헤더 · " + (run.header === "empty" ? "아무것도 안 꽂힘" :
      "지그가 꽂혀 있음" + (run.mcp === false ? " · 지그가 응답하지 않음" : "")), "panel-sub"));
    if (!cli && state.jig?.at > run.at) {
      report.append(el("p", "이 핀 결과는 최근 지그 점검 전에 측정했습니다.", "warning"));
    } else if (!cli && state.jig?.status === "fault") {
      const { confirmed, suspect } = state.jig;
      const wires = (confirmed.length ? confirmed : suspect).map(c => "#" + c.id).join("·");
      report.append(el("p", `지그 배선 이상${confirmed.length ? "" : " 의심"}: ${wires || "위치를 좁히지 못함"}. ` +
        "이상 있는 길은 빼고 핀을 판정했습니다. 선을 고친 뒤 다시 진단하세요.", "warning"));
    }
    report.append(countBar(pins));
    for (const status of order) {
      const group = pins.filter(p => p.status === status);
      if (!group.length) continue;
      const folded = ["ok", "unknown"].includes(status);
      const container = folded ? el("details") : report;
      if (folded) {
        container.append(el("summary", statusNames[status] + " " + group.length + "개 보기"));
        report.append(container);
      }
      for (const pin of group) {
        const card = el("div", "", "verdict");
        const heading = el("div", "", "pin-heading");
        heading.append(badge(status), el("strong", pin.name + " · " + pin.number + "번"));
        card.append(heading, el("p", pin.reason));
        if (pin.evidence.length) {
          const details = el("details");
          details.dataset.gpio = pin.gpio;
          details.append(el("summary", "측정 근거"), list(pin.evidence, "evidence"));
          details.ontoggle = () => {
            if (details.open) {
              closePin();
              selectedPin = pin.number;
              context();
            } else if (selectedPin === pin.number && $("pin-card").hidden) closePin();
          };
          card.append(details);
        }
        container.append(card);
      }
    }
    target.replaceChildren(map, report);
  }

  function control() {
    const jig = state.jig;
    const map = el("div", "", "legend-row");
    const root = document.createElementNS($("pi-board").namespaceURI, "svg");
    root.setAttribute("viewBox", "0 0 724 78");
    const ports = { 1: "3.3 V 전원", 3: "SDA(데이터)", 5: "SCL(박자)", 39: "GND(접지)" };
    state.pins.forEach(({ number }) => {
      const x = 2 + number % 2 * 36, y = 2 + Math.floor((number - 1) / 2) * 36;
      const active = number in ports;
      svg(root, "rect", { x: y, y: x, width: 32, height: 32, rx: 5, fill: active ? "var(--primary)" : "var(--bg-subtle)" });
      svg(root, "text", { x: y + 16, y: x + 23, "text-anchor": "middle", "font-size": 20,
        fill: active ? "var(--primary-fg)" : "var(--text-muted)" }, number);
      if (active) map.append(el("span", number + "번 · " + ports[number]));
    });
    $("control-header").replaceChildren(root, map);
    const rows = $("control-results");
    rows.replaceChildren();
    function check(label, pass, detail) {
      const card = el("div");
      const title = el("div", "", "panel-header");
      title.append(el("strong", label), pass == null ? el("span", jig ? "확인 못 함" : "대기", "pill pill-muted") :
        el("span", pass ? "정상" : "확인 필요", "pill " + (pass ? "pill-ok" : "pill-warn")));
      card.append(title, el("p", detail, "panel-sub"));
      rows.append(card);
    }
    const signals = [jig?.control?.["2"], jig?.control?.["3"]];
    const idle = signals.every(s => ["hi", "lo"].includes(s?.level)) ? signals.every(s => s.level === "hi") : null;
    const levels = signals.map((s, i) => "GPIO" + (i + 2) + " " +
      (s?.level === "hi" ? "높음" : s?.level === "lo" ? "낮음" : unknown) + (s?.mode ? " (" + s.mode + ")" : ""));
    check("통신선이 쉴 때", idle, "두 선의 신호가 모두 높아야 합니다." + (jig ? " " + levels.join(" · ") : ""));
    check("지그 응답", jig?.mcp, "MCP(지그 제어 칩)가 Pi에 답하는지 봅니다.");
    check("쓰기와 읽기", jig?.mcp ? jig.registers : null, "제어 칩에 보낸 숫자를 그대로 읽을 수 있어야 합니다.");
    const en = jig?.en_found || [];
    check("스위치를 켜는 선 4개", jig?.mcp && jig.registers ?
      [0, 5, 8, 11].every(bit => en.includes(bit)) : null,
      "MUX(신호 길을 고르는 스위치)를 켜는 선이 맞게 꽂혔는지 봅니다.");
  }

  function showStep(next) {
    const jig = state.jig;
    const blocked = !jig || jig.status === "control";
    step = !jig ? 1 : next === 3 && blocked ? 2 : next;
    for (let n = 1; n <= 3; n++) {
      const button = $("step-" + n);
      if (step === n) button.setAttribute("aria-current", "step");
      else button.removeAttribute("aria-current");
    }
    $("step-2").disabled = !jig;
    $("step-3").disabled = blocked;
    $("control-step").hidden = step !== 1;
    $("circuit-step").hidden = step !== 2;
    $("pins-results").hidden = step !== 3 || !state.pin_result;
    $("pin-start").hidden = !jig;
    $("run-pins").disabled = blocked || !!state.running || sending;
    text("run-jig", jig ? "다시 점검" : "지그 점검 시작");
    $("run-jig").classList.toggle("btn-primary", !jig || blocked);
    text("jig-title", step === 1 ? "지그를 움직이는 핀" :
      step === 2 ? "지그 회로 점검" : "Pi 핀 판정");
    text("jig-time", jig ? "마지막 지그 점검 · " + date(jig.at) : "");
    const pins = Object.keys({ ...jig?.excluded, ...jig?.pin_notes });
    text("pin-conditions", blocked ? "제어 이상을 먼저 해결한 뒤 다시 점검하세요." :
      jig.status === "fault" ? "이상 있는 길은 빼고 판정합니다. 먼저 배선을 고치면 더 정확하게 검사할 수 있습니다." :
      pins.length ? "③ Pi 핀 판정에서 " + pins.map(g => "GPIO" + g).join("·") + "의 반응을 확인하세요." :
      "서로 다른 두 길로 신호를 보내고 받을 수 있는지 봅니다.");
  }
  for (let n = 1; n <= 3; n++) $("step-" + n).onclick = () => {
    if (!state) return;
    closePin();
    showStep(n);
    context();
  };

  // Keep one copy of the drawing. Changing its viewBox never changes page geometry.
  const drawing = $("drawing");
  let board, full, view;
  const tags = [];
  function placeTags() {
    // Keep the numbers legible without letting them grow over the wiring on zoom.
    const size = Math.min(1, 1.2 * view.width / full.width);
    const placed = [];
    for (const { cx, cy, tag, leader } of tags) {
      const right = cx + 235 * size <= view.x + view.width;
      const x = cx + (right ? 142 : -142) * size;
      let y = cy;
      for (let i = 1; placed.some(([a, b]) => Math.abs(x - a) < 185 * size && Math.abs(y - b) < 90 * size); i++) {
        const offset = Math.ceil(i / 2) * 96 * size;
        const roomBelow = cy + offset < view.y + view.height - 44 * size;
        const roomAbove = cy - offset > view.y + 44 * size;
        y = cy + ((roomBelow && i % 2) || !roomAbove ? offset : -offset);
      }
      placed.push([x, y]);
      leader.setAttribute("x2", x);
      leader.setAttribute("y2", y);
      tag.setAttribute("transform", "translate(" + x + " " + y + ") scale(" + size + ")");
    }
  }
  function move(x, y, scale = 1) {
    if (!board) return;
    const width = Math.min(full.width, Math.max(145, view.width * scale));
    const height = width * full.height / full.width;
    const left = Math.max(full.x, Math.min(full.x + full.width - width, x - width / 2));
    const top = Math.max(full.y, Math.min(full.y + full.height - height, y - height / 2));
    view = { x: left, y: top, width, height };
    board.setAttribute("viewBox", [left, top, width, height].join(" "));
    if (!drag) placeTags();
  }
  function adjust(action) {
    if (!view) return;
    const dx = { left: -0.2, right: 0.2 }[action] || 0;
    const dy = { up: -0.2, down: 0.2 }[action] || 0;
    const factor = { in: 0.72, out: 1.4, reset: 20 }[action] || 1;
    move(view.x + view.width * (0.5 + dx), view.y + view.height * (0.5 + dy), factor);
  }
  for (const tool of all("[data-tool]")) tool.onclick = () => adjust(tool.dataset.tool);
  drawing.onkeydown = event => {
    const action = { "+": "in", "=": "in", "-": "out", ArrowLeft: "left",
      ArrowRight: "right", ArrowUp: "up", ArrowDown: "down", Home: "reset" }[event.key];
    if (!action) return;
    event.preventDefault();
    adjust(action);
  };
  drawing.addEventListener("wheel", event => {
    if (!event.ctrlKey || !board) return;
    event.preventDefault();
    adjust(event.deltaY < 0 ? "in" : "out");
  }, { passive: false });
  let drag, moved;
  drawing.onpointerdown = event => {
    if (event.button || !board) return;
    moved = false;
    drag = { x: event.clientX, y: event.clientY, view };
  };
  drawing.onpointermove = event => {
    if (!drag || !board) return;
    const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
    if (!moved && Math.hypot(dx, dy) < 5) return;
    moved = true;
    drawing.setPointerCapture(event.pointerId);
    const scale = board.getScreenCTM().a;
    move(drag.view.x + view.width / 2 - dx / scale, drag.view.y + view.height / 2 - dy / scale);
  };
  drawing.onpointerup = drawing.onpointercancel = () => { drag = null; };
  drawing.onclick = event => {
    const link = event.target.closest("[data-wire]");
    if (link && !moved) selectLink(link.dataset.wire);
  };

  function selectLink(id) {
    const wire = $("wire-" + id);
    if (!wire) return;
    board.querySelector(".active")?.classList.remove("active");
    wire.classList.add("active");
    for (const item of all("[data-link]")) {
      const active = item.dataset.link === id;
      item.setAttribute("aria-pressed", String(active));
      if (active) {
        const container = $("findings");
        const box = item.getBoundingClientRect(), bounds = container.getBoundingClientRect();
        if (box.bottom > bounds.bottom || box.top < bounds.top) container.scrollTop += box.top - bounds.top;
      }
    }
    note("wire-info", "#" + id + " · " + wire.dataset.a + " ↔ " + wire.dataset.b);
    const box = wire.getBBox();
    const width = Math.max(265, box.width + 150, (box.height + 150) * full.width / full.height);
    move(box.x + box.width / 2, box.y + box.height / 2, width / view.width);
  }

  async function wiring(jig) {
    if (!board) {
      const response = await fetch("/static/jig_board.svg");
      if (!response.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      if (state.jig?.at !== jig.at) return;
      board = doc.getElementById("jig-board");
      drawing.replaceChildren(board);
      const { x, y, width, height } = board.viewBox.baseVal;
      full = view = { x, y, width, height };
    }
    tags.length = 0;
    for (const mark of board.querySelectorAll(".tag,.leader")) mark.remove();
    for (const item of board.querySelectorAll(".wire")) item.setAttribute("class", "wire");
    board.classList.toggle("marked", !!(jig.confirmed.length + jig.suspect.length));
    const xs = [], ys = [];
    for (const kind of ["confirmed", "suspect"]) for (const link of jig[kind]) {
      const wire = $("wire-" + link.id);
      if (!wire) continue;
      wire.classList.add("marked", kind);
      wire.parentNode.append(wire);
      const line = wire.querySelector(".trace");
      const { x1, x2, y1, y2 } = line;
      xs.push(x1.baseVal.value, x2.baseVal.value);
      ys.push(y1.baseVal.value, y2.baseVal.value);
      const cx = (x1.baseVal.value + x2.baseVal.value) / 2;
      const cy = (y1.baseVal.value + y2.baseVal.value) / 2;
      const leader = svg(board, "line", { class: "leader", x1: cx, y1: cy,
        stroke: "#172234", "stroke-width": 6, "pointer-events": "none" });
      board.insertBefore(leader, board.querySelector(".tag"));
      const tag = svg(board, "g", { class: "tag", "data-wire": link.id });
      const certain = kind === "confirmed";
      tags.push({ cx, cy, tag, leader });
      svg(tag, "rect", { x: -86, y: -40, width: 172, height: 80, rx: certain ? 5 : 40,
        fill: certain ? "#c81232" : "#ffac22", stroke: "#172234", "stroke-width": 5 });
      svg(tag, "text", { y: 19, "text-anchor": "middle", fill: certain ? "white" : "#172234" },
        "#" + link.id);
    }
    if (!tags.length) return adjust("reset");
    // Include the board names along the top and at least half of the full drawing area.
    const left = Math.min(...xs), right = Math.max(...xs);
    const top = Math.min(-130, Math.min(...ys) - 60), bottom = Math.max(...ys) + 60;
    const width = Math.max(full.width * Math.SQRT1_2, right - left + 120, (bottom - top) * full.width / full.height);
    move((left + right) / 2, (top + bottom) / 2, width / view.width);
  }

  function circuit(jig) {
    if (!jig) return;
    const ok = jig.status === "ok";
    $("jig-summary").className = ok ? "good" : jig.confirmed.length ? "bad" : "warning";
    text("jig-summary", ok ? "✓ 지그 회로 정상 · " + jig.tested.toLocaleString("ko-KR") + "개 경로 확인" : jig.summary);
    const findings = $("findings");
    findings.replaceChildren();
    const confirmed = jig.confirmed.length, suspect = jig.suspect.length;
    if (confirmed || suspect) {
      const header = el("div", "", "toolbar");
      if (confirmed) header.append(el("span", "확정 " + confirmed + " · 실선", "pill pill-err"));
      if (suspect) header.append(el("span", "의심 " + suspect + " · 점선", "pill pill-warn"));
      findings.append(header);
      if (jig.status === "control") findings.append(list(jig.evidence));
      for (const [links, kind, name] of [[jig.confirmed, "confirmed", "확정"], [jig.suspect, "suspect", "의심"]]) {
        for (const link of links) {
          const pi = link.id.startsWith("GPIO");
          const row = el("button", "", "link-row " + kind);
          row.dataset.link = link.id;
          row.append(el("b", name + (pi ? "" : " #" + link.id)), el("strong", link.name),
            el("span", link.a + " ↔ " + link.b, "mono"), el("span", link.reason));
          row.onclick = () => {
            if (pi) {
              const pin = state.pins.find(p => p.name === link.id);
              if (pin) openPin(pin.number, row);
            } else selectLink(link.id);
          };
          findings.append(row);
        }
      }
    }
    if (jig.status !== "control" || !suspect) findings.append(el("h3", "측정 근거"), list(jig.evidence));
    if (jig.guidance.length) findings.append(el("h3", "확인할 곳"), list(jig.guidance, "warning"));
    if (jig.passed.length) findings.append(el("h3", "정상 확인"), list(jig.passed, "muted"));
    note("wire-info", "");
    $("repair").hidden = jig.status === "ok";
    text("blind-count", jig.blind.length + "개");
    $("blind-list").replaceChildren(...jig.blind.map(link =>
      el("li", "#" + link.id + " · " + link.name + " · " + link.a + " ↔ " + link.b)));
    $("blind").open = false;
    findings.scrollTop = 0;
    wiring(jig).catch(() => { drawing.textContent = "배선 그림을 불러오지 못했습니다."; });
  }

  let history = [], chatKey, pending = false, ready = false;
  const chatStorage = () => "rpi5_agent_pin_chat_v2_" + state.chat_id;
  function drawChat() {
    const messages = $("messages");
    messages.replaceChildren();
    $("welcome").hidden = history.some(item => item.role === "user");
    for (const item of history) {
      if (item.role === "divider") messages.append(el("p", item.content, "divider"));
      else {
        const row = el("div", "", "message " + item.role);
        if (item.role === "assistant") row.append(el("strong", "AI 진단 도우미"));
        row.append(el("p", item.content));
        messages.append(row);
      }
    }
    $("conversation").scrollTop = $("conversation").scrollHeight;
    $("message").disabled = $("model").disabled = $("send").disabled = !state || !ready || pending;
    $("clear").disabled = pending || !history.length;
    for (const button of all("#suggestions button")) button.disabled = $("send").disabled;
  }
  function syncChat() {
    if (chatKey !== chatStorage()) {
      chatKey = chatStorage();
      history = [];
      try {
        const saved = JSON.parse(read(chatKey));
        if (Array.isArray(saved)) history = saved.filter(m =>
          ["user", "assistant", "divider"].includes(m?.role) && typeof m.content === "string");
      } catch { /* Ignore malformed browser history. */ }
      $("message").value = "";
      if (ready && !pending) note("chat-state", "");
    } else if (state.latest?.status === "success" && state.latest.mode !== "info") {
      const { mode, at } = state.latest;
      if (history.at(-1)?.role === "divider") history.pop();
      history.push({ role: "divider", content: "새 진단 결과 반영됨 · " + modeNames[mode] + " " + date(at).slice(-5) });
      save(chatKey, JSON.stringify(history));
    }
    drawChat();
  }
  function context() {
    if (!state) return;
    const jig = state.jig;
    const pin = state.pins.find(p => p.number === selectedPin);
    const fault = state.pins.find(p => ["fault", "suspect"].includes(p.status));
    const sections = { home: "홈", cli: "CLI 진단", jig: step === 3 ? "Pi 핀 판정" : "지그 점검" };
    let label = sections[screen];
    const run = state.running;
    let prompts = ["어느 진단부터 하면 돼?", "CLI와 지그는 어떻게 달라?", "물음표는 무슨 뜻이야?"];
    if (run && run.device === state.device) {
      label = (label === modeNames[run.mode] ? label : label + " · " + modeNames[run.mode]) + " 진행 중";
      prompts = ["지금 어떤 검사를 하고 있어?", "검사 중에 주의할 점은?", "중지하면 어떻게 돼?"];
    } else if (pin) {
      label += " · " + pin.number + "번 " + pin.name + " · " + statusNames[pin.status];
      prompts = [pin.name + "은 어떤 핀이야?", "이 핀의 결과를 쉽게 설명해 줘.", "이 핀은 어떻게 확인해?"];
    } else if (screen === "jig" && step !== 3 && jig) {
      const id = jig.confirmed[0]?.id;
      label += " · " + (id ? "확정 " + jig.confirmed.length :
        jig.suspect.length ? "의심 " + jig.suspect.length : jig.summary) + " · " + date(jig.at).slice(-5);
      prompts = jig.status === "ok" ? ["지그가 정상인 근거는 뭐야?", "확인 못 한 부품은 뭐야?", "이제 뭘 하면 돼?"] :
        [id ? "왜 #" + id + "이라고 판단했어?" : "어느 선부터 확인할까?", "확정이랑 의심은 뭐가 달라?", "이제 뭘 하면 돼?"];
    } else if (screen === "cli" && !state.cli) {
      label += " · 시작 전";
      prompts = ["CLI로 어디까지 알 수 있어?", "검사 전에 뭘 빼야 해?", "신호가 고정된다는 게 뭐야?"];
    } else if (screen === "jig" && !jig) {
      label += " · 시작 전";
      prompts = ["지그는 어떤 역할을 해?", "지그 제어 핀은 어디야?", "먼저 확인할 게 있어?"];
    } else {
      if (fault) prompts = [fault.name + " 판정 근거가 뭐야?", "두 검사 결과가 다르면 어떻게 봐?", "이제 뭘 하면 돼?"];
      else if (state.cli || state.pin_result) prompts = ["이번 진단 결과를 알려 줘.", "검사하지 않은 핀은 뭐야?", "이제 뭘 하면 돼?"];
      const at = screen === "cli" ? state.cli?.at : screen === "jig" ? state.pin_result?.at : state.latest?.at;
      label += " · " + (fault ? fault.name + " " + statusNames[fault.status] : deviceName()) +
        (at ? " · " + date(at).slice(-5) : "");
    }
    text("context", label);
    text("dock-context", label);
    $("context").title = label;
    if ($("suggestions").dataset.context === label) return;
    $("suggestions").dataset.context = label;
    $("suggestions").replaceChildren(...prompts.map(prompt => {
      const button = el("button", prompt, "btn btn-ghost");
      button.type = "button";
      button.disabled = pending || !ready;
      button.onclick = () => {
        $("message").value = prompt;
        $("chat-form").requestSubmit();
      };
      return button;
    }));
  }

  async function loadModels() {
    $("retry").hidden = true;
    note("chat-state", "");
    try {
      const data = await api("chat/models");
      const models = new Set([data.default_model, ...data.models]);
      $("model").replaceChildren(...Array.from(models, id => new Option(id, id)));
      ready = data.key_configured;
      if (!ready) note("chat-state", "AI 연결 키가 설정되지 않았습니다. 서버 설정을 확인하세요.");
    } catch (error) {
      note("chat-state", error.message);
      $("retry").hidden = false;
    }
    drawChat();
  }
  $("retry").onclick = loadModels;
  $("settings-toggle").onclick = () => {
    $("settings").hidden = !$("settings").hidden;
    $("settings-toggle").setAttribute("aria-expanded", String(!$("settings").hidden));
  };
  $("clear").onclick = () => {
    history = [];
    save(chatKey, "[]");
    if (ready) note("chat-state", "");
    drawChat();
  };
  function drawer(open) {
    $("chat").classList.toggle("open", open);
    $("dashboard").inert = open;
    $("chat-open").setAttribute("aria-expanded", String(open));
    if (open) ($("message").disabled ? $("chat-close") : $("message")).focus();
    else if (matchMedia("(max-width: 1099px)").matches) $("chat-open").focus();
  }
  $("chat-open").onclick = () => drawer(true);
  $("chat-close").onclick = () => drawer(false);
  matchMedia("(min-width: 1100px)").addEventListener("change", () => drawer(false));
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || $("confirm").open) return;
    if ($("chat").classList.contains("open")) drawer(false);
    else if (selectedPin) $("pin-close").click();
  });
  $("message").onkeydown = event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $("chat-form").requestSubmit();
    }
  };
  $("chat-form").onsubmit = async event => {
    event.preventDefault();
    const content = $("message").value.trim();
    if (!content || !ready || pending || !state) return;
    pending = true;
    const key = chatKey;
    const question = { role: "user", content };
    history.push(question);
    $("message").value = "";
    note("chat-state", "답변을 기다리고 있어요.");
    drawChat();
    try {
      const reply = await api("chat", {
        messages: history.filter(m => m.role !== "divider").slice(-32)
          .map(m => ({ role: m.role, content: m.content.slice(0, 8000) })),
        model: $("model").value, screen, device: state.device, pin: selectedPin,
        step: screen === "jig" ? step : null,
      });
      if (key !== chatKey) return;
      history.push({ role: "assistant", content: reply.content });
      save(key, JSON.stringify(history));
      note("chat-state", "");
    } catch (error) {
      if (key !== chatKey) return;
      history = history.filter(item => item !== question);
      $("message").value = content;
      note("chat-state", error.message);
    } finally {
      pending = false;
      if (key !== chatKey) note("chat-state", "");
      drawChat();
      $("message").focus({ preventScroll: true });
    }
  };

  function screenNav() {
    const hash = location.hash.slice(1);
    screen = ["home", "cli", "jig"].includes(hash) ? hash : "home";
    for (const link of all(".tab-line a")) {
      const active = link.hash === "#" + screen;
      if (active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
      $("page-" + link.hash.slice(1)).hidden = !active;
    }
    $("scenario").hidden = screen === "home";
    closePin();
    window.scrollTo(0, 0);
  }
  window.addEventListener("hashchange", screenNav);

  function progress() {
    const run = state.running;
    $("progress").hidden = !run;
    for (const control of all("[id^='run-']:is(button), #scenario, #device, [name=header]")) {
      control.disabled = !!run || sending;
    }
    if (!state.jig || state.jig.status === "control") $("run-pins").disabled = true;
    if (!run) return;
    const otherDevice = run.device !== state.device;
    text("phase", (otherDevice ? "다른 기기 · " : "") + modeNames[run.mode] + " · " + run.message);
    text("elapsed", run.elapsed + "초 경과");
    $("cancel").disabled = otherDevice || sending;
    if (run.total) {
      $("meter").max = run.total;
      $("meter").value = run.done;
      text("percent", Math.round(100 * run.done / run.total) + "%");
    } else {
      $("meter").removeAttribute("value");
      text("percent", "");
    }
  }

  function render() {
    const { connected, latest, device, jig, cli, pin_result: pinResult } = state;
    text("connection", connected == null ? "연결 확인 중" : connected ? "연결됨" : "응답 없음");
    $("connection").className = connected == null ? "muted" : connected ? "good" : "bad";
    const snapshot = [device, state.chat_id, latest?.id].join(":");
    if (snapshot !== lastSnapshot) {
      const switched = $("device").value !== device;
      lastSnapshot = snapshot;
      closePin();
      if (switched) {
        $("scenario").replaceChildren(...state.scenarios.map(item => new Option(item.label, item.id)));
        $("header-empty").checked = true;
      }
      $("device").replaceChildren(...state.devices.map(item => {
        const model = !fake() && item.id === device ? state.info?.model : null;
        return new Option(item.label + (model && model !== item.label ? " · " + model : ""), item.id);
      }));
      $("device").value = device;
      $("device").title = state.info?.model || deviceName();
      $("examples").hidden = $("chat-example").hidden = !fake();
      for (const item of all(".duration")) item.textContent = duration(item.dataset.mode);
      showInfo();
      drawBoard();
      header($("home-header"), state.pins);
      $("counts").replaceChildren(...countBar(state.pins).children);
      const last = [jig?.at, cli?.at, pinResult?.at].filter(Boolean).sort().pop();
      text("last-test", last ? "마지막 진단 · " + date(last) : "진단 기록 없음");
      $("cli-guide").open = !cli;
      results("cli");
      results("jig");
      control();
      if (jig) circuit(jig);
      showStep(!jig ? 1 : pinResult?.at > jig.at ? 3 : 2);
      syncChat();
    }
    note("run-note", !state.running && latest && latest.status !== "success" ?
      latest.message + " " + date(latest.at) : "");
    progress();
    context();
  }

  let timer, sequence = 0, autoRead = true;
  async function poll(device = state?.device || "") {
    clearTimeout(timer);
    const ticket = ++sequence;
    try {
      const next = await api("api/state?device=" + encodeURIComponent(device));
      if (ticket !== sequence) return;
      state = next;
      render();
      note("page-error", "");
      if (autoRead && !state.running) {
        autoRead = false;
        if (!state.info?.at || Date.now() - Date.parse(state.info.at) > 600000) return run("info");
      }
    } catch (error) {
      if (ticket !== sequence) return;
      note("page-error", error.message);
    }
    if (ticket === sequence) timer = setTimeout(() => poll(device), state?.running ? 1000 : 10000);
  }

  async function run(mode) {
    if (sending || !state || (mode !== "cancel" && state.running)) return;
    const body = { mode, device: state.device, confirm: mode !== "info" };
    if (fake()) body.scenario = $("scenario").value;
    if (mode === "cli") body.header = $("header-empty").checked ? "empty" : "jig";
    if (!fake() && !["info", "cancel"].includes(mode)) {
      const action = {
        cli: "다른 부품을 빼고 헤더 선택을 확인하세요. 핀 안쪽에서 신호를 주고받습니다.",
        jig: "지그만 연결하세요. 제어 칩을 움직여 배선이 이어졌는지 검사합니다.",
        pins: "지그만 연결하세요. 핀 사이에 신호를 보내고 반응을 잽니다.",
      };
      const dialog = $("confirm");
      text("confirm-title", modeNames[mode] + " · " + deviceName());
      text("confirm-message", action[mode] + " 예상 시간은 " + duration(mode) +
        "입니다. 이상이 많으면 1분 정도 더 걸릴 수 있습니다.");
      dialog.returnValue = "";
      dialog.showModal();
      const accepted = await new Promise(resolve => {
        dialog.onclose = () => resolve(dialog.returnValue === "start");
      });
      if (!accepted) return;
    }
    clearTimeout(timer);
    sequence++;
    sending = true;
    progress();
    try {
      await api(mode === "cancel" ? "api/cancel" : "api/run", mode === "cancel" ? {} : body);
      sending = false;
      await poll();
    } catch (error) {
      sending = false;
      await poll();
      note("page-error", error.message);
    }
  }
  for (const mode of ["info", "cli", "jig", "pins"]) $("run-" + mode).onclick = () => run(mode);
  $("cancel").onclick = () => run("cancel");
  $("device").onchange = () => {
    const device = $("device").value;
    $("device").value = state.device;
    $("device").disabled = true;
    autoRead = true;
    poll(device);
  };

  screenNav();
  poll();
  loadModels();
})();
