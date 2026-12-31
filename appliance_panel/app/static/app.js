"use strict";

/* ============================================================================
   ATELIER HOME — 全屋建築級中控牆前端引擎
   安全與相容紀律：
   1. 嚴格遵守 CSP：絕不使用任何 inline style、DOM .style 操作或動態 <style>
   2. 零 XSS：所有動態資料一律以 textContent 與標準 DOM/SVG API 建立，嚴禁 innerHTML
   3. 鐵門長按只做準備，確認後才送；讀不到的狀態一律照實說不知道
   ============================================================================ */

const SVG_NS = "http://www.w3.org/2000/svg";
const HOLD_DURATION_MS = 800;
const HOLD_RING_CIRC = 106.81; // 2 * PI * 17
const AC_ARC_LEN = 284.84;     // 2 * PI * 68 * (240 / 360)
const POLL_MS = 5000;
const STALE_MS = 15000;              // 這麼久沒有新資料就不再相信畫面
const GATE_ARM_MS = 10000;           // 長按後沒確認就取消
const GATE_FALLBACK_COOLDOWN_SEC = 65; // 須與 app/gate.py 的 GATE_COOLDOWN_SECONDS 相同
const GATE_RESULT_KEEP_MS = 180000;
const GATE_NOT_SENT_KEEP_MS = 15000;
const GATE_MASTER_TIMEOUT_MS = 30000; // 打開總開關要先等通知送達；須大於 routes/admin.py 的 GATE_NOTICE_LIMIT_SECONDS

const MODE_LABELS = {
  cool: "冷氣",
  dry: "除濕",
  fan_only: "送風",
  auto: "自動",
};

const MODE_CODES = {
  cool: "COOLING",
  dry: "DEHUMIDIFY",
  fan_only: "AIRFLOW",
  auto: "AUTO CLIMATE",
};

// 讀不到的各種情況，一律中性顏色
const MISSING_LABELS = {
  stale: "未知",
  noread: "讀不到",
  unavailable: "離線",
  unknown: "未知",
  not_found: "找不到",
  other: "其他",
};

const COVER_STATUS_ZH = {
  open: "打開",
  closed: "合上",
  opening: "打開中",
  closing: "合上中",
  stopped: "停住",
};

const WASHER_STATUS_ZH = {
  running: "運轉中",
  idle: "沒有運轉",
  paused: "暫停中",
};

const WEEKDAYS_ZH = ["週日", "週一", "週二", "週三", "週四", "週五", "週六"];

const state = {
  user: null,
  home: null,
  stale: false,
  lastOkAt: 0,
  activeTab: "control",
  mood: "sleep",
  pollTimer: null,
  clockTimer: null,
  toastTimer: null,
  gate: { armed: false, armTimer: null, sending: false, result: null, serverLockUntil: 0, localLockUntil: 0 },
  gateMaster: { enabled: false, sending: false, note: "" },
  adminSeq: 0,
};

const tileRegistry = new Map();

/* ============================================================================
   DOM & SVG Helpers (Strict XSS-Safe, Zero innerHTML, Zero .style)
   ============================================================================ */

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  if (attrs) {
    Object.keys(attrs).forEach((k) => {
      node.setAttribute(k, String(attrs[k]));
    });
  }
  return node;
}

function svgIcon(symbolId, className) {
  const svg = svgEl("svg", className ? { class: className } : null);
  const use = svgEl("use", { href: "#" + symbolId });
  svg.appendChild(use);
  return svg;
}

function clearNode(node) {
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
}

function showToast(msg, isError) {
  const box = document.getElementById("toast");
  const txt = document.getElementById("toast-text");
  txt.textContent = msg;
  box.classList.toggle("err", Boolean(isError));
  box.classList.remove("hidden");
  if (state.toastTimer) clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => {
    box.classList.add("hidden");
  }, 3400);
}

/* ============================================================================
   Architectural Ambient Light Field (60fps Canvas 2D — 100% CSP Compliant)
   ============================================================================ */

const ambient = (function createAmbientField() {
  const PALETTES = {
    home: {
      blobA: [236, 174, 108, 0.24],
      blobB: [152, 184, 152, 0.16],
      blobC: [218, 136, 86, 0.16],
      cursor: [235, 168, 96, 0.16],
      mote: [214, 154, 92],
      pulse: [224, 138, 66],
    },
    out: {
      blobA: [186, 176, 164, 0.18],
      blobB: [156, 168, 164, 0.14],
      blobC: [176, 154, 136, 0.12],
      cursor: [192, 174, 152, 0.12],
      mote: [164, 150, 136],
      pulse: [188, 146, 108],
    },
    sleep: {
      blobA: [66, 82, 136, 0.28],
      blobB: [224, 148, 78, 0.14],
      blobC: [48, 58, 98, 0.26],
      cursor: [228, 166, 98, 0.14],
      mote: [232, 186, 128],
      pulse: [232, 172, 104],
    },
  };

  let canvas = null;
  let ctx = null;
  let width = 0;
  let height = 0;
  let rafId = null;
  let reducedMotion = false;
  let targetMood = "sleep";

  // Live interpolated RGBA arrays
  const cur = {
    blobA: PALETTES.sleep.blobA.slice(),
    blobB: PALETTES.sleep.blobB.slice(),
    blobC: PALETTES.sleep.blobC.slice(),
    cursor: PALETTES.sleep.cursor.slice(),
  };

  const pointer = { x: 0.5, y: 0.35, tx: 0.5, ty: 0.35, active: false };
  const pulses = [];
  const motes = [];

  for (let i = 0; i < 24; i += 1) {
    motes.push({
      x: Math.random(),
      y: Math.random(),
      r: 0.8 + Math.random() * 1.9,
      vx: (Math.random() - 0.5) * 0.00018,
      vy: -0.00012 - Math.random() * 0.00022,
      phase: Math.random() * Math.PI * 2,
    });
  }

  function lerpArr(arr, target, factor) {
    for (let i = 0; i < arr.length; i += 1) {
      arr[i] += (target[i] - arr[i]) * factor;
    }
  }

  function rgba(arr, alphaMult) {
    const a = Math.max(0, Math.min(1, arr[3] * (alphaMult !== undefined ? alphaMult : 1)));
    return (
      "rgba(" +
      Math.round(arr[0]) +
      "," +
      Math.round(arr[1]) +
      "," +
      Math.round(arr[2]) +
      "," +
      a.toFixed(3) +
      ")"
    );
  }

  function resize() {
    if (!canvas) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.max(1, Math.floor(width * dpr));
    canvas.height = Math.max(1, Math.floor(height * dpr));
    if (ctx) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    if (reducedMotion) {
      renderFrame(performance.now());
    }
  }

  function drawBlob(cx, cy, radius, colorArr) {
    const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, radius);
    g.addColorStop(0, rgba(colorArr, 1));
    g.addColorStop(0.55, rgba(colorArr, 0.35));
    g.addColorStop(1, rgba(colorArr, 0));
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.arc(cx, cy, radius, 0, Math.PI * 2);
    ctx.fill();
  }

  function renderFrame(now) {
    if (!ctx) return;
    const pal = PALETTES[targetMood] || PALETTES.home;
    lerpArr(cur.blobA, pal.blobA, 0.045);
    lerpArr(cur.blobB, pal.blobB, 0.045);
    lerpArr(cur.blobC, pal.blobC, 0.045);
    lerpArr(cur.cursor, pal.cursor, 0.06);

    pointer.x += (pointer.tx - pointer.x) * 0.075;
    pointer.y += (pointer.ty - pointer.y) * 0.075;

    ctx.clearRect(0, 0, width, height);

    const t = now * 0.00022;
    const minDim = Math.min(width, height);

    // Three architectural breathing caustic light pools
    drawBlob(
      width * (0.18 + Math.sin(t * 0.9) * 0.06),
      height * (0.16 + Math.cos(t * 0.7) * 0.05),
      Math.max(width, height) * 0.52,
      cur.blobA
    );
    drawBlob(
      width * (0.84 + Math.cos(t * 0.8) * 0.05),
      height * (0.28 + Math.sin(t * 0.65) * 0.06),
      Math.max(width, height) * 0.44,
      cur.blobB
    );
    drawBlob(
      width * (0.52 + Math.sin(t * 0.55 + 1.4) * 0.08),
      height * (0.86 + Math.cos(t * 0.6) * 0.05),
      Math.max(width, height) * 0.48,
      cur.blobC
    );

    // Interactive pointer/touch soft warm halo
    if (pointer.active) {
      drawBlob(pointer.x * width, pointer.y * height, minDim * 0.38, cur.cursor);
    }

    // Floating warm dust motes
    const moteRgb = pal.mote;
    for (let i = 0; i < motes.length; i += 1) {
      const m = motes[i];
      if (!reducedMotion) {
        m.x += m.vx;
        m.y += m.vy;
        if (m.y < -0.02) {
          m.y = 1.02;
          m.x = Math.random();
        }
        if (m.x < -0.02) m.x = 1.02;
        if (m.x > 1.02) m.x = -0.02;
      }
      const shimmer = 0.22 + 0.22 * Math.sin(now * 0.0014 + m.phase);
      ctx.fillStyle =
        "rgba(" + moteRgb[0] + "," + moteRgb[1] + "," + moteRgb[2] + "," + shimmer.toFixed(3) + ")";
      ctx.beginPath();
      ctx.arc(m.x * width, m.y * height, m.r, 0, Math.PI * 2);
      ctx.fill();
    }

    // Shockwave light pulses
    for (let i = pulses.length - 1; i >= 0; i -= 1) {
      const p = pulses[i];
      const age = (now - p.start) / p.duration;
      if (age >= 1) {
        pulses.splice(i, 1);
        continue;
      }
      const ease = 1 - Math.pow(1 - age, 3);
      const radius = 24 + ease * Math.max(width, height) * 0.85;
      const alpha = (1 - age) * 0.34;
      const g = ctx.createRadialGradient(p.x, p.y, radius * 0.65, p.x, p.y, radius);
      g.addColorStop(0, "rgba(" + p.rgb[0] + "," + p.rgb[1] + "," + p.rgb[2] + ",0)");
      g.addColorStop(
        0.75,
        "rgba(" + p.rgb[0] + "," + p.rgb[1] + "," + p.rgb[2] + "," + alpha.toFixed(3) + ")"
      );
      g.addColorStop(1, "rgba(" + p.rgb[0] + "," + p.rgb[1] + "," + p.rgb[2] + ",0)");
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(p.x, p.y, radius, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  function loop(now) {
    renderFrame(now);
    if (!document.hidden && !reducedMotion) {
      rafId = requestAnimationFrame(loop);
    } else {
      rafId = null;
    }
  }

  function start() {
    if (rafId !== null || reducedMotion || document.hidden) return;
    rafId = requestAnimationFrame(loop);
  }

  function init() {
    canvas = document.getElementById("ambient-canvas");
    if (!canvas) return;
    ctx = canvas.getContext("2d");
    if (!ctx) return;

    reducedMotion = Boolean(
      window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
    resize();
    window.addEventListener("resize", resize);

    window.addEventListener(
      "pointermove",
      (ev) => {
        if (!width || !height) return;
        pointer.tx = ev.clientX / width;
        pointer.ty = ev.clientY / height;
        pointer.active = true;
      },
      { passive: true }
    );

    window.addEventListener("pointerleave", () => {
      pointer.active = false;
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden && rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      } else {
        start();
      }
    });

    if (reducedMotion) {
      renderFrame(performance.now());
    } else {
      start();
    }
  }

  function setMood(mood) {
    if (PALETTES[mood]) {
      targetMood = mood;
      if (reducedMotion) renderFrame(performance.now());
    }
  }

  function triggerPulse(x, y, moodOverride) {
    const pal = PALETTES[moodOverride || targetMood] || PALETTES.home;
    pulses.push({
      x: typeof x === "number" ? x : width * 0.5,
      y: typeof y === "number" ? y : height * 0.3,
      start: performance.now(),
      duration: 950,
      rgb: pal.pulse,
    });
    start();
  }

  return { init, setMood, triggerPulse };
})();

/* ============================================================================
   Live Architectural Clock & Mood Management
   ============================================================================ */

function getGreetingByHour() {
  const h = new Date().getHours();
  if (h < 5) return "夜深了，早點休息";
  if (h < 11) return "早安，祝今天順心";
  if (h < 17) return "午安，家裡一切安好";
  if (h < 22) return "傍晚好，今天辛苦了";
  return "晚安，準備好好休息";
}

function updateClock() {
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, "0");
  const mm = String(now.getMinutes()).padStart(2, "0");
  const dateStr =
    now.getMonth() + 1 + "月" + now.getDate() + "日 " + WEEKDAYS_ZH[now.getDay()];

  const hEl = document.getElementById("clock-hours");
  const mEl = document.getElementById("clock-minutes");
  const dEl = document.getElementById("clock-date");
  const gEl = document.getElementById("greeting-sub");

  if (hEl) hEl.textContent = hh;
  if (mEl) mEl.textContent = mm;
  if (dEl) dEl.textContent = dateStr;
  if (gEl) gEl.textContent = getGreetingByHour();
}

function setWallMood(_mood, originEl) {
  // 全屋無燈光切換需求，固定維持使用者最喜歡的深暮暖琥珀（sleep）質感主題
  const locked = "sleep";
  state.mood = locked;
  document.documentElement.dataset.mood = locked;
  ambient.setMood(locked);

  if (originEl && typeof originEl.getBoundingClientRect === "function") {
    const rect = originEl.getBoundingClientRect();
    ambient.triggerPulse(rect.left + rect.width * 0.5, rect.top + rect.height * 0.5, locked);
  }
}

/* ============================================================================
   API Transport
   ============================================================================ */

// 連不上、逾時、回應看不懂都回 {ok:false}，呼叫端一定拿得到結果
async function apiFetch(path, options) {
  const { timeoutMs, ...rest } = options || {};
  const opts = Object.assign(
    {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(timeoutMs || 12000),
    },
    rest
  );
  if (opts.body && typeof opts.body === "object") {
    opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers);
    opts.body = JSON.stringify(opts.body);
  }
  let resp;
  let data;
  try {
    resp = await fetch(path, opts);
  } catch (_) {
    return { ok: false, status: 0, data: { code: "NETWORK", message: "連不上主控板" } };
  }
  try {
    data = await resp.json();
  } catch (_) {
    return { ok: false, status: resp.status, data: { code: "PARSE_ERROR", message: "回應格式錯誤" } };
  }
  if (resp.status === 401 && path !== "/api/auth/login" && path !== "/api/auth/me") {
    handleLoggedOut("登入已過期或此裝置已被撤銷，請重新登入");
  }
  return { ok: resp.ok, status: resp.status, data };
}

/* ============================================================================
   Login & Shell
   ============================================================================ */

function avatarChar(name) {
  return name ? Array.from(name)[0] : "家";
}

function showLoginView(reason) {
  document.getElementById("app-view").classList.add("hidden");
  document.getElementById("login-view").classList.remove("hidden");
  const err = document.getElementById("login-error");
  err.textContent = reason || "";
  err.classList.toggle("hidden", !reason);
}

function handleLoggedOut(reason) {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = null;
  state.user = null;
  state.home = null;
  state.stale = false;
  state.gateMaster.note = "";
  disarmGate();
  setWallMood("home");
  showLoginView(reason || "");
}

async function loadDemoHints() {
  const res = await apiFetch("/api/auth/demo-info");
  const box = document.getElementById("demo-box");
  const list = document.getElementById("demo-accounts");
  if (!res.ok || !res.data.demo_mode || !Array.isArray(res.data.accounts)) {
    box.classList.add("hidden");
    return;
  }
  clearNode(list);
  res.data.accounts
    .filter((acct) => acct.role === "owner")
    .forEach((acct) => {
      const btn = el("button", "demo-acct-btn");
      btn.type = "button";
      btn.appendChild(el("span", "", acct.display_name + "（" + acct.username + "）"));
      btn.appendChild(el("span", "demo-acct-meta", "站主"));
      btn.addEventListener("click", () => {
        document.getElementById("login-username").value = acct.username;
        document.getElementById("login-password").value = acct.password;
        document.getElementById("login-device").value = "我的手機（預覽）";
        showToast("已帶入測試帳密，請按「進入全屋主控牆」登入");
      });
      list.appendChild(btn);
    });
  box.classList.remove("hidden");
}

async function enterApp(user) {
  state.user = user;
  document.getElementById("login-view").classList.add("hidden");
  document.getElementById("app-view").classList.remove("hidden");

  const ch = avatarChar(user.display_name);
  const topAv = document.getElementById("top-avatar");
  const meAv = document.getElementById("me-avatar");
  topAv.textContent = ch;
  meAv.textContent = ch;
  topAv.classList.toggle("owner", user.role === "owner");
  meAv.classList.toggle("owner", user.role === "owner");

  updateClock();
  document.getElementById("greeting-main").textContent = user.display_name + "，歡迎回家";
  document.getElementById("me-name").textContent =
    (user.role === "owner" ? "站主 · " : "") + user.display_name;
  document.getElementById("me-meta").textContent = "裝置：" + (user.device_label || "行動裝置");

  document.getElementById("tab-btn-admin").classList.toggle("hidden", user.role !== "owner");
  switchTab("control");

  await refreshHomeState();
  if (state.pollTimer) clearInterval(state.pollTimer);
  let ticks = 0;
  state.pollTimer = setInterval(() => {
    if (!state.user) return;
    refreshHomeState();
    ticks += 1;
    if (ticks % 3 === 0 && state.activeTab === "admin" && state.user.role === "owner") {
      refreshAdminData();
    }
  }, POLL_MS);
}

function switchTab(tabName) {
  if (tabName === "admin" && (!state.user || state.user.role !== "owner")) {
    return;
  }
  state.activeTab = tabName;
  document.getElementById("tab-btn-control").classList.toggle("active", tabName === "control");
  document.getElementById("tab-btn-admin").classList.toggle("active", tabName === "admin");
  document.getElementById("panel-control").classList.toggle("hidden", tabName !== "control");
  document.getElementById("panel-admin").classList.toggle("hidden", tabName !== "admin");
  if (tabName === "admin") {
    refreshAdminData();
  }
}

/* ============================================================================
   Home State
   ============================================================================ */

let stateSeq = 0;
let appliedSeq = 0;

async function refreshHomeState() {
  if (!state.user) return;
  const seq = ++stateSeq;
  const res = await apiFetch("/api/state");
  // 晚到的舊回應不可蓋掉新的；登出後的回應丟掉
  if (seq < appliedSeq || !state.user || res.status === 401) return;
  appliedSeq = seq;
  if (res.ok && res.data.ok && Array.isArray(res.data.devices)) {
    state.home = res.data;
    state.stale = false;
    state.lastOkAt = Date.now();
    const gate = gateDevice();
    if (gate) {
      state.gate.serverLockUntil = Date.now() + (gate.state.cooldown_remaining_sec || 0) * 1000;
    }
  } else {
    state.stale = true;
  }
  renderHome();
}

function renderHome() {
  renderNotices();
  renderSummaryStrip();
  renderGateCard();
  renderRooms();
}

// 畫面用的狀態：讀不到最新資料時一律不沿用舊值
function viewStatus(dev) {
  if (state.stale) return "stale";
  if (state.home.code !== "OK") return "noread";
  return (dev.state && dev.state.status) || "unknown";
}

// 這些狀態下連「不看現值」的按鈕也停用
function controlsBlocked(status) {
  return status === "stale" || status === "noread" || status === "not_found";
}

function statusText(status, known) {
  return known[status] || MISSING_LABELS[status] || "未知";
}

function renderNotices() {
  const wrap = document.getElementById("notice-area");
  clearNode(wrap);
  const add = (text, tone) => wrap.appendChild(el("div", "notice " + tone, text));
  if (state.stale) {
    add("連不上主控板，畫面上的狀態不是最新的，控制已停用。", "danger");
    return;
  }
  const home = state.home;
  if (home.code === "HA_AUTH_INVALID") {
    add("HA 憑證失效：已停止所有家電連線，要更新憑證並重新啟動主控板。", "danger");
  } else if (home.code === "HA_TOKEN_MISSING") {
    add("主控板沒有拿到 HA 權杖：家電狀態讀不到，要重新啟動主控板。", "danger");
  } else if (home.code !== "OK") {
    add("HA 連不上：家電狀態讀不到，控制已停用。", "danger");
  }
  const notify = home.notify || {};
  if (notify.code === "NOTIFY_FAILED") {
    const last = notify.last_failure;
    add(
      "通知失敗：近 24 小時 " + notify.failed_24h + " 筆沒送到 Telegram" +
        (last ? "（最近一筆 " + taipeiTime(last.ts) + "，" + notifyCodeText(last.error_code) + "）" : "") + "。",
      "danger"
    );
  } else if (notify.code === "NOTIFY_MOCK") {
    add("通知是模擬模式，不會真的送到手機。", "info");
  }
}

function makeTelemetryPill(text, tone) {
  const pill = el("span", "tele-pill" + (tone ? " " + tone : ""));
  const dot = el("span", "led-dot" + (tone === "danger" ? " led-danger" : tone === "warn" ? " led-amber" : ""));
  dot.setAttribute("aria-hidden", "true");
  pill.appendChild(dot);
  pill.appendChild(el("span", "", text));
  return pill;
}

function renderSummaryStrip() {
  const wrap = document.getElementById("summary-strip");
  clearNode(wrap);
  if (!state.home) return;
  const devices = state.home.devices;

  if (state.stale || state.home.code !== "OK") {
    wrap.appendChild(makeTelemetryPill("家電狀態：讀不到", "danger"));
  } else {
    const acs = devices.filter((d) => d.kind === "climate");
    const on = acs.filter((d) => viewStatus(d) === "on").length;
    const unsure = acs.filter((d) => !["on", "off"].includes(viewStatus(d))).length;
    if (acs.length) {
      wrap.appendChild(
        makeTelemetryPill("冷氣運轉 " + on + " 台" + (unsure ? " · " + unsure + " 台不明" : ""), on ? "warn" : "")
      );
    }
  }

  if (gateDevice()) {
    wrap.appendChild(makeTelemetryPill("鐵門遠端：" + gateView().pill, ""));
  }

  devices
    .filter((d) => d.kind === "sensor_washer")
    .forEach((d) => {
      const st = viewStatus(d);
      let text = d.name + "：" + statusText(st, WASHER_STATUS_ZH);
      if (st === "running" && typeof d.state.remaining_min === "number") {
        text += " · 剩 " + d.state.remaining_min + " 分";
      }
      wrap.appendChild(makeTelemetryPill(text, st === "running" ? "warn" : ""));
    });

  if (state.home.adapter_mode !== "ha") {
    wrap.appendChild(makeTelemetryPill("全屋模擬器模式", "warn"));
  }
}

/* ============================================================================
   鐵門：長按只是「準備」，再點「看過了，送出」才送
   畫面不顯示、也不推測門的位置
   ============================================================================ */

function gateDevice() {
  return state.home ? state.home.devices.find((d) => d.kind === "gate") : undefined;
}

function gateLockSeconds() {
  const until = Math.max(state.gate.serverLockUntil, state.gate.localLockUntil);
  return Math.max(0, Math.ceil((until - Date.now()) / 1000));
}

function gateView() {
  const g = gateDevice().state;
  const secs = gateLockSeconds();
  const countdown = secs > 0 ? secs + " 秒後才能再按。" : "";
  if (state.stale) {
    return { ready: false, pill: "未知", reason: "連不上主控板，現在不能按。" + countdown };
  }
  if (g.availability === "DISABLED") {
    return {
      ready: false,
      pill: "已停用",
      reason: "鐵門遠端總開關是關的（預設就是關），所以不能按。站主到「管理與紀錄」分頁啟用後才能用。",
    };
  }
  if (state.gate.sending) return { ready: false, pill: "送出中", reason: "送出中，請稍候。" };
  if (secs > 0) return { ready: false, pill: "冷卻中", reason: "冷卻中，" + countdown };
  if (g.availability === "COOLDOWN") {
    return { ready: false, pill: "冷卻中", reason: "冷卻中，剩多久還不確定，請稍候。" };
  }
  if (state.home.code !== "OK") {
    return { ready: false, pill: "無法使用", reason: "讀不到 HA，現在不能按。" };
  }
  if (g.availability !== "READY") {
    return { ready: false, pill: "無法使用", reason: "找不到鐵門腳本或它無法使用，現在不能按。" };
  }
  return { ready: true, pill: "可操作", reason: "" };
}

// 回傳 [文字, 色調]；本機剛送的結果優先，其次是伺服器記得的上一筆指令
function gateResultText() {
  const local = state.gate.result;
  const last = gateDevice().state.last_command;
  if (state.gate.sending) return ["送出中", "info"];
  if (local && local.kind === "lost") {
    if (Date.now() - local.at < GATE_RESULT_KEEP_MS) return ["結果不明，先看攝影機", "warn"];
  }
  if (local && local.kind === "not_sent" && Date.now() - local.at < GATE_NOT_SENT_KEEP_MS) {
    return [local.message.includes("沒有送出") ? local.message : "沒有送出：" + local.message, "warn"];
  }
  // 伺服器記的上一筆要確定是「這一次」才可蓋掉本機結果，舊指令的「已觸發」不能冒充
  let fresh = !state.stale && last && last.age_sec * 1000 < GATE_RESULT_KEEP_MS;
  if (fresh && local && local.kind === "sent") fresh = last.command_id >= local.commandId;
  if (fresh && local && local.kind === "lost") {
    fresh = last.result === "TRIGGERED" && state.lastOkAt - last.age_sec * 1000 >= local.sentAt - 5000;
  }
  if (fresh) {
    if (last.result === "TRIGGERED") {
      return ["已觸發：繼電器有動作（" + last.age_sec + " 秒前送出）。門的位置請看攝影機。", "info"];
    }
    if (last.result === "SENT_UNKNOWN") {
      const wait = last.confirm_remaining_sec;
      return ["已送出、結果不明，先看攝影機" + (wait > 0 ? "（等待確認 " + wait + " 秒）" : ""), "warn"];
    }
    return ["上一次沒有送出（" + last.age_sec + " 秒前）", "info"];
  }
  if (local && local.kind === "sent" && Date.now() - local.at < GATE_RESULT_KEEP_MS) {
    return ["已送出、結果不明，先看攝影機", "warn"];
  }
  return ["", "info"];
}

function renderGateCard() {
  const gate = gateDevice();
  const card = document.getElementById("gate-card");
  card.classList.toggle("hidden", !gate);
  document.querySelector(".wall-top").classList.toggle("no-gate", !gate);
  if (!gate) return;

  const view = gateView();
  if (!view.ready) disarmGate();
  document.getElementById("gate-title").textContent = gate.name;
  document.getElementById("gate-status-text").textContent = view.pill;

  const reason = document.getElementById("gate-reason");
  reason.textContent = view.reason;
  reason.classList.toggle("hidden", !view.reason);

  const evidence = document.getElementById("gate-evidence");
  evidence.classList.toggle("hidden", state.stale || gate.state.evidence === "OK");

  const [text, tone] = gateResultText();
  const result = document.getElementById("gate-result");
  result.textContent = text;
  result.className = "gate-result " + tone + (text ? "" : " hidden");

  const hold = document.getElementById("btn-gate-hold");
  hold.disabled = !view.ready;
  const secs = gateLockSeconds();
  hold.querySelector(".hold-label").textContent = state.gate.sending ? "送出中" : "鐵門切換";
  hold.querySelector(".hold-sub").textContent = state.gate.sending
    ? "請稍候"
    : !view.ready
      ? secs > 0 ? "冷卻 " + secs + " 秒" : "現在不能按"
      : state.gate.armed ? "請按下方確認" : "長按 0.8 秒";
  document.getElementById("gate-confirm").classList.toggle("hidden", !state.gate.armed);
}

function disarmGate() {
  state.gate.armed = false;
  if (state.gate.armTimer) clearTimeout(state.gate.armTimer);
  state.gate.armTimer = null;
  const box = document.getElementById("gate-confirm");
  if (box) box.classList.add("hidden");
}

function armGate() {
  if (!gateDevice() || !gateView().ready) return;
  disarmGate();
  state.gate.result = null;
  state.gate.armed = true;
  state.gate.armTimer = setTimeout(() => {
    disarmGate();
    renderHome();
  }, GATE_ARM_MS);
  renderHome();
}

async function sendGate() {
  const gate = gateDevice();
  if (!gate || !state.gate.armed || !gateView().ready) return;
  disarmGate();
  state.gate.sending = true;
  const sentAt = Date.now();
  renderHome();

  const res = await apiFetch("/api/devices/" + encodeURIComponent(gate.device_id) + "/action", {
    method: "POST",
    body: { action: "toggle", params: {} },
    timeoutMs: 30000,
  });
  const data = res.data || {};
  state.gate.sending = false;
  const now = Date.now();
  const serverSecs = data.cooldown_remaining_sec || 0;

  if (data.result === "SENT_UNKNOWN") {
    state.gate.result = { kind: "sent", at: now, commandId: data.command_id };
    state.gate.localLockUntil = now + (serverSecs || GATE_FALLBACK_COOLDOWN_SEC) * 1000;
  } else if (data.result === "NOT_SENT" || [400, 401, 403, 429].includes(res.status)) {
    state.gate.result = { kind: "not_sent", at: now, message: data.message || "操作未允許" };
    state.gate.localLockUntil = now + serverSecs * 1000;
  } else {
    // 連不上、逾時、看不懂的回應：可能已經送出，照冷卻停用
    state.gate.result = { kind: "lost", at: now, sentAt };
    state.gate.localLockUntil = now + GATE_FALLBACK_COOLDOWN_SEC * 1000;
  }
  if (!state.user) return;
  renderHome();
  await refreshHomeState();
}

function bindGateHoldButton(buttonEl) {
  const ringFill = buttonEl.querySelector(".hold-ring-fill");
  const barFill = buttonEl.querySelector(".hold-bar-fill");
  let rafId = null;
  let startTs = 0;

  function setProgress(ratio) {
    ringFill.setAttribute("stroke-dashoffset", (HOLD_RING_CIRC * (1 - ratio)).toFixed(2));
    barFill.setAttribute("stroke-dashoffset", (100 * (1 - ratio)).toFixed(2));
  }

  function stop() {
    if (rafId !== null) cancelAnimationFrame(rafId);
    rafId = null;
    buttonEl.dataset.holding = "false";
    setProgress(0);
  }

  function tick(now) {
    const ratio = Math.max(0, Math.min(1, (now - startTs) / HOLD_DURATION_MS));
    setProgress(ratio);
    if (ratio >= 1) {
      stop();
      armGate();
      return;
    }
    rafId = requestAnimationFrame(tick);
  }

  function start() {
    if (buttonEl.disabled || rafId !== null) return;
    startTs = performance.now();
    buttonEl.dataset.holding = "true";
    rafId = requestAnimationFrame(tick);
  }

  buttonEl.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    start();
  });
  ["pointerup", "pointerleave", "pointercancel", "blur", "keyup"].forEach((name) =>
    buttonEl.addEventListener(name, stop)
  );
  buttonEl.addEventListener("keydown", (ev) => {
    if (ev.key !== " " && ev.key !== "Enter") return;
    ev.preventDefault();
    if (!ev.repeat) start();
  });
  const card = buttonEl.closest(".gate-panel");
  ["contextmenu", "selectstart"].forEach((name) => card.addEventListener(name, (ev) => ev.preventDefault()));
}

/* ============================================================================
   Device Actions
   ============================================================================ */

async function sendDeviceAction(dev, action, params, label) {
  const res = await apiFetch("/api/devices/" + encodeURIComponent(dev.device_id) + "/action", {
    method: "POST",
    body: { action, params: params || {} },
    timeoutMs: 30000,
  });
  if (res.status === 401) return;
  const data = res.data || {};
  const prefix = dev.name + " " + label;
  if (res.ok && data.ok) {
    const unsure = data.state && ["unknown", "unavailable", "not_found"].includes(data.state.status);
    showToast(prefix + "：已送出" + (unsure ? "，目前狀態未知" : ""));
  } else if (
    data.code === "HA_RESULT_UNKNOWN" ||
    data.code === "NETWORK" ||
    data.code === "PARSE_ERROR" ||
    !data.code
  ) {
    showToast(prefix + "：結果不明，請確認設備後再操作", true);
  } else {
    showToast(prefix + "：" + (data.message || "沒有成功"), true);
  }
  await refreshHomeState();
}

/* ============================================================================
   Room Modules (Reconciled In-Place)
   ============================================================================ */

function actionButton(text, className, onClick) {
  const b = el("button", className || "", text);
  b.type = "button";
  b.addEventListener("click", onClick);
  return b;
}

function tempBandFor(temp) {
  if (temp <= 22) return "cool";
  if (temp <= 25) return "sage";
  if (temp <= 27) return "amber";
  return "warm";
}

function moduleHead(titleText) {
  const head = el("div", "module-head");
  const titleWrap = el("div", "module-title-wrap");
  titleWrap.appendChild(el("span", "module-title", titleText));
  const statusPill = el("span", "status-pill");
  head.appendChild(titleWrap);
  head.appendChild(statusPill);
  return { head, titleWrap, statusPill };
}

function createClimateModule(initialDev) {
  const tile = el("div", "module-card is-climate climate-module");
  let currentDev = initialDev;

  const { head, titleWrap, statusPill } = moduleHead(initialDev.name);
  if (initialDev.one_way_ir) {
    const irChip = el("span", "ir-chip");
    irChip.appendChild(svgIcon("i-ir"));
    irChip.appendChild(el("span", "", "IR 單向"));
    titleWrap.appendChild(irChip);
  }
  tile.appendChild(head);

  const setTemp = (next) =>
    sendDeviceAction(currentDev, "set_temperature", { temperature: next }, "設定 " + next + "°C");
  const clampTemp = (t) => Math.max(currentDev.min_temp, Math.min(currentDev.max_temp, t));

  const stage = el("div", "climate-dial-stage");
  const btnMinus = actionButton("−", "dial-stepper", () =>
    setTemp(clampTemp(Math.ceil(currentDev.state.temperature) - 1))
  );
  btnMinus.setAttribute("aria-label", initialDev.name + " 降低溫度");

  const dialWrap = el("div", "dial-wrap");
  const dialSvg = svgEl("svg", { class: "ac-dial-svg", viewBox: "0 0 200 172", "aria-hidden": "true" });
  dialSvg.appendChild(svgEl("circle", { class: "ac-airflow-halo", cx: "100", cy: "96", r: "84" }));
  const ticksGroup = svgEl("g", { class: "ac-ticks" });
  for (let i = 0; i <= 24; i += 1) {
    const rad = ((150 + i * 10) * Math.PI) / 180;
    const isMajor = i % 2 === 0;
    const rInner = isMajor ? 75.5 : 77.5;
    ticksGroup.appendChild(
      svgEl("line", {
        class: isMajor ? "ac-tick ac-tick-major" : "ac-tick",
        x1: (100 + rInner * Math.cos(rad)).toFixed(2),
        y1: (96 + rInner * Math.sin(rad)).toFixed(2),
        x2: (100 + 82 * Math.cos(rad)).toFixed(2),
        y2: (96 + 82 * Math.sin(rad)).toFixed(2),
      })
    );
  }
  dialSvg.appendChild(ticksGroup);
  const arcPathD = "M 41.11 130 A 68 68 0 1 1 158.89 130";
  dialSvg.appendChild(svgEl("path", { class: "ac-arc-track", d: arcPathD }));
  const arcFill = svgEl("path", {
    class: "ac-arc-fill",
    d: arcPathD,
    "stroke-dasharray": AC_ARC_LEN.toFixed(2),
    "stroke-dashoffset": AC_ARC_LEN.toFixed(2),
  });
  dialSvg.appendChild(arcFill);
  const knobGroup = svgEl("g", { class: "ac-knob-group", transform: "rotate(0 100 96)" });
  knobGroup.appendChild(svgEl("circle", { class: "ac-knob-dot", cx: "100", cy: "28", r: "5.5" }));
  dialSvg.appendChild(knobGroup);
  dialWrap.appendChild(dialSvg);

  const readout = el("div", "dial-readout");
  const tempRow = el("div", "dial-temp-row");
  const tempValEl = el("span", "dial-temp-val");
  tempRow.appendChild(tempValEl);
  tempRow.appendChild(el("span", "dial-temp-unit", "°C"));
  const modeCodeEl = el("span", "dial-mode-code");
  readout.appendChild(tempRow);
  readout.appendChild(modeCodeEl);
  dialWrap.appendChild(readout);

  const btnPlus = actionButton("+", "dial-stepper", () =>
    setTemp(clampTemp(Math.floor(currentDev.state.temperature) + 1))
  );
  btnPlus.setAttribute("aria-label", initialDev.name + " 提高溫度");

  stage.appendChild(btnMinus);
  stage.appendChild(dialWrap);
  stage.appendChild(btnPlus);
  tile.appendChild(stage);

  const modes =
    initialDev.allowed_modes && initialDev.allowed_modes.length
      ? initialDev.allowed_modes
      : ["cool", "dry", "fan_only", "auto"];
  const segRow = el("div", "mode-seg-bar");
  const modeButtons = new Map();
  modes.forEach((m) => {
    const b = actionButton(MODE_LABELS[m] || m, "mode-seg-btn", () =>
      sendDeviceAction(currentDev, "set_mode", { mode: m }, "切換" + (MODE_LABELS[m] || m))
    );
    modeButtons.set(m, b);
    segRow.appendChild(b);
  });
  tile.appendChild(segRow);

  const pwrRow = el("div", "ctrl-row-2");
  const bOn = actionButton("開", "", () => sendDeviceAction(currentDev, "power", { state: "on" }, "開"));
  const bOff = actionButton("關", "", () => sendDeviceAction(currentDev, "power", { state: "off" }, "關"));
  bOn.setAttribute("aria-label", initialDev.name + " 開");
  bOff.setAttribute("aria-label", initialDev.name + " 關");
  pwrRow.appendChild(bOn);
  pwrRow.appendChild(bOff);
  tile.appendChild(pwrRow);

  if (initialDev.hint) {
    const hintEl = el("div", "ir-note-box");
    hintEl.appendChild(svgIcon("i-ir"));
    hintEl.appendChild(el("span", "", initialDev.hint));
    tile.appendChild(hintEl);
  }

  function update(dev) {
    currentDev = dev;
    const st = viewStatus(dev);
    const known = st === "on" || st === "off";
    const isOn = st === "on";
    const temp = known && typeof dev.state.temperature === "number" ? dev.state.temperature : null;
    const mode = isOn ? dev.state.mode : null;
    const span = Math.max(1, dev.max_temp - dev.min_temp);
    const ratio = temp === null ? 0 : Math.max(0, Math.min(1, (temp - dev.min_temp) / span));
    const blocked = controlsBlocked(st);

    tile.dataset.status = st;
    tile.dataset.power = isOn ? "on" : "off";
    tile.dataset.tempBand = temp === null ? "none" : tempBandFor(temp);

    const text = isOn
      ? (MODE_LABELS[mode] || "其他") + "運轉"
      : statusText(st, { off: "已關閉" });
    statusPill.textContent = text + (known && dev.one_way_ir ? "（推定）" : "");
    statusPill.className = isOn ? "status-pill" : "status-pill off";

    tempValEl.textContent = temp === null ? "--" : String(temp);
    modeCodeEl.textContent = isOn ? MODE_CODES[mode] || "OTHER" : known ? "OFF" : "NO DATA";
    arcFill.setAttribute("stroke-dashoffset", (AC_ARC_LEN * (1 - ratio)).toFixed(2));
    knobGroup.setAttribute("transform", "rotate(" + (-120 + ratio * 240).toFixed(1) + " 100 96)");
    knobGroup.setAttribute("visibility", temp === null ? "hidden" : "visible");

    btnMinus.disabled = temp === null || temp <= dev.min_temp;
    btnPlus.disabled = temp === null || temp >= dev.max_temp;
    modeButtons.forEach((btn, m) => {
      btn.classList.toggle("on", mode === m);
      btn.disabled = blocked;
    });
    bOn.disabled = blocked;
    bOff.disabled = blocked;
    bOn.className = isOn ? "btn-brass" : "";
    bOff.className = st === "off" ? "btn-muted" : "";
  }

  update(initialDev);
  return { root: tile, update };
}

function createCoverModule(initialDev) {
  const tile = el("div", "module-card is-cover curtain-module");
  let currentDev = initialDev;
  tile.dataset.sheer = initialDev.name.indexOf("紗") !== -1 ? "true" : "false";

  const { head, statusPill } = moduleHead(initialDev.name);
  tile.appendChild(head);

  const stage = el("div", "curtain-stage");
  const safeId = initialDev.device_id.replace(/[^a-z0-9_-]/gi, "");
  const gradId = "sky-" + safeId;
  const beamId = "beam-" + safeId;
  const svg = svgEl("svg", { class: "curtain-svg", viewBox: "0 0 220 96", "aria-hidden": "true" });
  const defs = svgEl("defs");
  const skyGrad = svgEl("linearGradient", { id: gradId, x1: "0", y1: "0", x2: "0", y2: "1" });
  skyGrad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#F5DFC2" }));
  skyGrad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#E4C59E" }));
  defs.appendChild(skyGrad);
  const beamGrad = svgEl("linearGradient", { id: beamId, x1: "0", y1: "0", x2: "1", y2: "1" });
  beamGrad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#FFF7E8", "stop-opacity": "0.85" }));
  beamGrad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#FFF7E8", "stop-opacity": "0.05" }));
  defs.appendChild(beamGrad);
  svg.appendChild(defs);
  svg.appendChild(
    svgEl("rect", { class: "window-sky", x: "18", y: "14", width: "184", height: "72", rx: "3", fill: "url(#" + gradId + ")" })
  );
  svg.appendChild(
    svgEl("polygon", { class: "window-sunbeam", points: "34,14 148,14 188,86 74,86", fill: "url(#" + beamId + ")" })
  );
  svg.appendChild(svgEl("line", { class: "window-mullion", x1: "110", y1: "14", x2: "110", y2: "86" }));
  svg.appendChild(svgEl("line", { class: "window-mullion", x1: "18", y1: "50", x2: "202", y2: "50" }));
  svg.appendChild(svgEl("rect", { class: "window-frame", x: "18", y: "14", width: "184", height: "72", rx: "3" }));
  [["left", 18, [36, 54, 72, 90]], ["right", 110, [128, 146, 164, 182]]].forEach(([side, x, pleats]) => {
    const panel = svgEl("g", { class: "curtain-panel-" + side });
    panel.appendChild(svgEl("rect", { class: "curtain-fabric", x, y: "14", width: "92", height: "74", rx: "1" }));
    pleats.forEach((px) => {
      panel.appendChild(svgEl("line", { class: "curtain-pleat", x1: px, y1: "15", x2: px, y2: "87" }));
    });
    svg.appendChild(panel);
  });
  svg.appendChild(svgEl("line", { class: "curtain-rod", x1: "10", y1: "12", x2: "210", y2: "12" }));
  svg.appendChild(svgEl("circle", { cx: "10", cy: "12", r: "2.5", fill: "#7B634B", stroke: "none" }));
  svg.appendChild(svgEl("circle", { cx: "210", cy: "12", r: "2.5", fill: "#7B634B", stroke: "none" }));
  stage.appendChild(svg);
  tile.appendChild(stage);

  const row = el("div", "ctrl-row-3");
  const bOpen = actionButton("打開", "", () => sendDeviceAction(currentDev, "open", {}, "打開"));
  const bStop = actionButton("停", "", () => sendDeviceAction(currentDev, "stop", {}, "停止"));
  const bClose = actionButton("合上", "", () => sendDeviceAction(currentDev, "close", {}, "合上"));
  [bOpen, bStop, bClose].forEach((b) => row.appendChild(b));
  tile.appendChild(row);

  function update(dev) {
    currentDev = dev;
    const st = viewStatus(dev);
    const known = st in COVER_STATUS_ZH;
    // 不知道位置就不畫布簾，免得看起來像拉上了
    tile.dataset.curtain = known ? st : "none";
    statusPill.textContent = statusText(st, COVER_STATUS_ZH);
    statusPill.className =
      st === "open" || st === "opening" ? "status-pill" : st === "stopped" ? "status-pill run" : "status-pill off";
    [bOpen, bStop, bClose].forEach((b) => {
      b.disabled = controlsBlocked(st);
    });
  }

  update(initialDev);
  return { root: tile, update };
}

function createTvModule(initialDev) {
  const tile = el("div", "module-card is-tv tv-module");
  let currentDev = initialDev;

  const { head, statusPill } = moduleHead(initialDev.name);
  tile.appendChild(head);

  const stage = el("div", "tv-stage");
  const meta = el("div", "tv-screen-meta");
  const screenBadge = el("span", "tv-screen-badge");
  const volReadout = el("span", "tv-vol-readout");
  meta.appendChild(screenBadge);
  meta.appendChild(volReadout);
  const eq = el("div", "tv-eq");
  eq.setAttribute("aria-hidden", "true");
  ["eq-b1", "eq-b2", "eq-b3", "eq-b4", "eq-b5"].forEach((cls) => eq.appendChild(el("span", "eq-bar " + cls)));
  stage.appendChild(meta);
  stage.appendChild(eq);
  tile.appendChild(stage);

  const pwrRow = el("div", "ctrl-row-2");
  const bOn = actionButton("開", "", () => sendDeviceAction(currentDev, "power", { state: "on" }, "開"));
  const bOff = actionButton("關", "", () => sendDeviceAction(currentDev, "power", { state: "off" }, "關"));
  bOn.setAttribute("aria-label", initialDev.name + " 開");
  bOff.setAttribute("aria-label", initialDev.name + " 關");
  pwrRow.appendChild(bOn);
  pwrRow.appendChild(bOff);
  tile.appendChild(pwrRow);

  const row = el("div", "ctrl-row-3");
  const bVolDown = actionButton("音量 −", "tv-ctrl-btn", () => sendDeviceAction(currentDev, "vol_down", {}, "音量調小"));
  const bVolUp = actionButton("音量 +", "tv-ctrl-btn", () => sendDeviceAction(currentDev, "vol_up", {}, "音量調大"));
  const bMute = actionButton("靜音", "tv-ctrl-btn", () =>
    sendDeviceAction(currentDev, "mute", {}, currentDev.state.muted ? "取消靜音" : "靜音")
  );
  [bVolDown, bVolUp, bMute].forEach((b) => row.appendChild(b));
  tile.appendChild(row);

  function update(dev) {
    currentDev = dev;
    const st = viewStatus(dev);
    const known = st === "on" || st === "off";
    const isOn = st === "on";
    const muted = known && typeof dev.state.muted === "boolean" ? dev.state.muted : null;
    const vol = known && typeof dev.state.volume === "number" ? dev.state.volume : null;
    const blocked = controlsBlocked(st);
    const volText = vol === null ? "音量不明" : "音量 " + vol;

    tile.dataset.status = st;
    tile.dataset.power = isOn ? "on" : "off";
    tile.dataset.muted = muted === false ? "false" : "true";
    statusPill.className = isOn ? "status-pill" : "status-pill off";
    statusPill.textContent = isOn ? (muted ? "靜音" : volText) : statusText(st, { off: "已關閉" });
    screenBadge.textContent = isOn ? "HOME CINEMA · ACTIVE" : known ? "HOME CINEMA · OFF" : "HOME CINEMA · NO DATA";
    volReadout.textContent = isOn ? (muted ? "MUTED" : vol === null ? "VOL --" : "VOL " + vol) : "--";

    bOn.disabled = blocked;
    bOff.disabled = blocked;
    bOn.className = isOn ? "btn-brass" : "";
    bOff.className = st === "off" ? "btn-muted" : "";
    bVolDown.disabled = blocked;
    bVolUp.disabled = blocked;
    bMute.disabled = blocked || muted === null;
    bMute.textContent = muted ? "取消靜音" : "靜音";
    bMute.classList.toggle("active-mute", muted === true);
  }

  update(initialDev);
  return { root: tile, update };
}

function createWasherDrumSvg() {
  const svg = svgEl("svg", { class: "washer-drum-svg", viewBox: "0 0 24 24", "aria-hidden": "true" });
  svg.appendChild(svgEl("rect", { x: "3.5", y: "2.5", width: "17", height: "19", rx: "2.4" }));
  svg.appendChild(svgEl("path", { d: "M7 6h2.5M15.5 6h1.2" }));
  svg.appendChild(svgEl("circle", { cx: "12", cy: "13.5", r: "5" }));
  const rotor = svgEl("g", { class: "washer-rotor" });
  rotor.appendChild(svgEl("path", { d: "M9.5 13.5a2.5 2.5 0 0 1 5 0" }));
  rotor.appendChild(svgEl("circle", { cx: "12", cy: "13.5", r: "1" }));
  svg.appendChild(rotor);
  return svg;
}

function createSentinelRow(initialDev) {
  const row = el("div", "sentinel-item");
  const dial = el("div", "sentinel-dial");
  dial.appendChild(initialDev.kind === "sensor_washer" ? createWasherDrumSvg() : svgIcon("i-win"));
  const body = el("div", "sentinel-body");
  const detailEl = el("span", "");
  body.appendChild(el("b", "", initialDev.name));
  body.appendChild(detailEl);
  const badge = el("span", "status-pill");
  row.appendChild(dial);
  row.appendChild(body);
  row.appendChild(badge);

  function update(dev) {
    const st = viewStatus(dev);
    let detail;
    let running = false;
    if (dev.kind === "sensor_washer") {
      running = st === "running";
      badge.textContent = statusText(st, WASHER_STATUS_ZH);
      const rem = dev.state.remaining_min;
      detail = !running
        ? "只看狀態，不能控制"
        : typeof rem === "number" ? "剩餘 " + rem + " 分鐘" : "剩餘時間未知";
    } else {
      badge.textContent = statusText(st, { open: "開啟", closed: "閉合" });
      detail = "只看狀態，不能控制";
    }
    row.dataset.status = st;
    row.dataset.running = running ? "true" : "false";
    detailEl.textContent = detail;
    badge.className =
      running || st === "open" ? "status-pill run" : st === "closed" ? "status-pill" : "status-pill off";
  }

  update(initialDev);
  return { root: row, update };
}

const MODULE_FACTORIES = {
  climate: createClimateModule,
  cover: createCoverModule,
  media_player: createTvModule,
};

function renderRooms() {
  if (!state.home) return;
  const containers = {
    "1f": document.getElementById("room-1f-tiles"),
    "2f": document.getElementById("room-2f-tiles"),
    status: document.getElementById("room-status-list"),
  };
  const titles = state.home.room_titles || {};
  ["1f", "2f"].forEach((room) => {
    document.getElementById("room-" + room + "-title").textContent = titles[room] || "";
  });
  state.home.devices.forEach((dev) => {
    const existing = tileRegistry.get(dev.device_id);
    if (existing) {
      existing.update(dev);
      return;
    }
    const target = containers[dev.room];
    let factory = null;
    if (dev.room === "status") {
      if (dev.kind === "sensor_washer" || dev.kind === "binary_sensor") factory = createSentinelRow;
    } else {
      factory = MODULE_FACTORIES[dev.kind];
    }
    if (!target || !factory) return;
    const entry = factory(dev);
    target.appendChild(entry.root);
    tileRegistry.set(dev.device_id, entry);
  });
}

/* ============================================================================
   Owner Admin Console
   ============================================================================ */

// 管理頁白話對照；查不到的代碼一律照原文顯示
const ROLE_ZH = { owner: "站主", family: "成員", nova: "語音助理", system: "系統", anonymous: "未登入" };
const CHANNEL_ZH = { web: "主控網頁", private_link: "內部連線", system: "系統" };
const ACTION_ZH = {
  login: "登入",
  logout: "登出",
  revoke_session: "撤銷裝置",
  toggle: "切換鐵門",
  set_gate_remote: "切換鐵門遠端總開關",
  owner_password_sync: "更新站主密碼",
  admin_access: "開啟管理頁",
  web_access: "網頁存取",
  web_session: "使用網頁",
  nova_access: "語音助理連線",
  nova_auth: "語音助理驗證",
  create_family_user: "新增帳號",
  set_user_active: "啟用或停用帳號",
  power: "電源",
  set_temperature: "調整溫度",
  set_mode: "切換模式",
  open: "打開",
  close: "合上",
  stop: "停止",
  vol_up: "音量調大",
  vol_down: "音量調小",
  mute: "靜音",
  run_scene: "執行組合動作",
};
const CODE_ZH = {
  OK: "完成",
  LOGIN_OK: "登入成功",
  LOGOUT_OK: "已登出",
  INVALID_CREDENTIALS: "帳號或密碼錯誤",
  ACCOUNT_LOCKED: "帳號暫時鎖定",
  LOGIN_RATE_LIMITED: "登入嘗試太頻繁",
  RATE_LIMITED_ACTOR: "操作太頻繁",
  RATE_LIMITED_GLOBAL: "全部操作太頻繁",
  WEB_SOURCE_FORBIDDEN: "這個網路位址不能使用網頁",
  OWNER_SOURCE_FORBIDDEN: "不是已登記的站主裝置",
  FORBIDDEN_OWNER_ONLY: "只有站主可以使用",
  NOVA_SOURCE_FORBIDDEN: "語音助理的連線來源不對",
  INVALID_NOVA_KEY: "語音助理驗證失敗",
  OWNER_PASSWORD_UPDATED: "站主密碼已更新",
  DEVICE_NOT_ALLOWED: "設備不在允許清單",
  DEVICE_READ_ONLY: "這個設備只能看狀態",
  ACTION_NOT_ALLOWED: "不允許這個動作",
  INVALID_PARAMS: "內容格式錯誤",
  TEMP_OUT_OF_RANGE: "溫度超出範圍",
  GATE_SENT_UNKNOWN: "已送出、結果不明",
  GATE_TRIGGERED: "已觸發",
  GATE_EXTERNAL_TRIGGER: "不是主控板送出的鐵門動作",
  GATE_REMOTE_DISABLED: "鐵門遠端是關的",
  GATE_NOT_CONFIGURED: "設備表沒有鐵門",
  GATE_NOTICE_NOT_DELIVERED: "通知沒有送達，總開關沒有打開",
  GATE_REMOTE_CANCELLED: "等待通知時被關閉，總開關沒有打開",
  GATE_REMOTE_RATE_LIMITED: "打開總開關太頻繁",
  GATE_COOLDOWN: "鐵門冷卻中",
  GATE_SCRIPT_UNAVAILABLE: "鐵門腳本無法使用",
  HA_AUTH_INVALID: "Home Assistant 憑證失效",
  HA_TOKEN_MISSING: "沒有拿到 Home Assistant 權杖",
  HA_UNAVAILABLE: "Home Assistant 連不上",
  HA_REJECTED: "Home Assistant 拒絕指令",
  HA_SERVICE_ERROR: "家電指令失敗",
  HA_RESULT_UNKNOWN: "結果不明",
  GATE_EVIDENCE_UNAVAILABLE: "讀不到鐵門動作紀錄",
  STATE_UNKNOWN: "讀不到目前狀態",
  UNAUTHORIZED: "登入已失效",
};
const EVENT_ZH = {
  gate_action: "鐵門指令",
  gate_external: "鐵門非預期動作",
  gate_remote_opening: "鐵門遠端總開關即將開啟",
  new_device_login: "新裝置登入",
  notify_test: "通知設定測試",
};
const NOTIFY_CODE_ZH = {
  OK: "正常",
  PENDING: "等待送出",
  MOCK_NOT_SENT: "模擬模式，沒有送出",
  TELEGRAM_NOT_CONFIGURED: "尚未設定 Telegram",
  TELEGRAM_NETWORK_ERROR: "網路連不上",
  TELEGRAM_TIMEOUT: "期限內沒有確認送達",
  TELEGRAM_INTERRUPTED: "送出途中被中斷",
  TELEGRAM_SEND_FAILED: "送出失敗",
};
const ADAPTER_ZH = { ha: "已接 Home Assistant", mock: "模擬家電" };

function plain(table, code) {
  return Object.prototype.hasOwnProperty.call(table, code) ? table[code] : String(code);
}

function notifyCodeText(code) {
  const http = /^TELEGRAM_HTTP_(\d+)$/.exec(code);
  return http ? "Telegram 回應錯誤 " + http[1] : plain(NOTIFY_CODE_ZH, code);
}

const TAIPEI_TIME = new Intl.DateTimeFormat("en-US", {
  timeZone: "Asia/Taipei",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

// 「12/23 22:48」（台灣時間）；讀不懂的值照原文
function taipeiTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  const p = {};
  TAIPEI_TIME.formatToParts(date).forEach((part) => (p[part.type] = part.value));
  return p.month + "/" + p.day + " " + p.hour + ":" + p.minute;
}

function auditDeviceText(id) {
  const dev = state.home && state.home.devices.find((d) => d.device_id === id);
  if (dev) return dev.name;
  if (id === "-") return "無";
  if (id === "admin") return "管理頁";
  // 稽核寫入時冒號可能已換成底線
  const m = /^(session|user_id|user)[:_](.+)$/.exec(id);
  if (!m) return String(id);
  return (m[1] === "session" ? "登入裝置 #" : m[1] === "user" ? "帳號 " : "帳號 #") + m[2];
}

async function refreshAdminData() {
  if (!state.user || state.user.role !== "owner") return;
  const seq = ++state.adminSeq;
  const [sysRes, sessRes, notifRes, auditRes] = await Promise.all([
    apiFetch("/api/admin/system"),
    apiFetch("/api/admin/sessions"),
    apiFetch("/api/admin/notifications?limit=30"),
    apiFetch("/api/admin/audit?limit=80"),
  ]);

  if (seq !== state.adminSeq) return; // 已經有更新的一次，舊回應不可蓋掉它
  if (sysRes.ok) renderAdminSystem(sysRes.data.system);
  if (sessRes.ok) renderAdminSessions(sessRes.data.sessions);
  if (notifRes.ok) renderAdminNotifications(notifRes.data.notifications);
  if (auditRes.ok) renderAdminAudit(auditRes.data.logs);
}

function renderGateMaster() {
  const { enabled, sending, note } = state.gateMaster;
  const card = document.getElementById("admin-master-card");
  card.dataset.enabled = enabled ? "true" : "false";
  document.getElementById("admin-gate-led").className = "led-dot " + (enabled ? "led-amber" : "");
  document.getElementById("admin-gate-label").textContent = enabled ? "遠端控制：啟用中" : "遠端控制：停用（預設）";
  document.getElementById("admin-gate-sub").textContent = enabled
    ? "主控板可以送出鐵門指令，每次都會發 Telegram 通知"
    : "停用時主控板上的鐵門按鈕不能按";
  document.getElementById("btn-toggle-gate-master-text").textContent = sending
    ? "送出中"
    : enabled ? "停用鐵門遠端" : "啟用鐵門遠端";
  const btn = document.getElementById("btn-toggle-gate-master");
  btn.className = "master-switch-btn " + (enabled ? "btn-danger" : "btn-brass");
  btn.dataset.nextEnabled = enabled ? "0" : "1";
  btn.disabled = sending;
  const noteEl = document.getElementById("admin-gate-note");
  noteEl.textContent = note;
  noteEl.classList.toggle("hidden", !note);
}

async function toggleGateMaster(ev) {
  const master = state.gateMaster;
  if (master.sending) return;
  const nextEnabled = ev.currentTarget.dataset.nextEnabled === "1";
  master.sending = true;
  master.note = "";
  renderGateMaster();
  const res = await apiFetch("/api/admin/gate-remote", {
    method: "POST",
    body: { enabled: nextEnabled },
    timeoutMs: GATE_MASTER_TIMEOUT_MS,
  });
  master.sending = false;
  if (!state.user) return; // 等待期間登入失效，已回到登入頁
  if (!res.ok) {
    master.note = res.status ? (res.data && res.data.message) || "切換失敗" : "連不上主控板，切換結果不明";
    showToast(master.note, true);
  } else {
    master.enabled = nextEnabled;
    showToast(nextEnabled ? "已啟用鐵門遠端控制" : "已停用鐵門遠端控制");
  }
  await refreshHomeState();
  await refreshAdminData();
  renderGateMaster();
}

function renderAdminSystem(sys) {
  // 設備表沒有鐵門時，總開關也不出現
  document.getElementById("admin-master-card").classList.toggle("hidden", Boolean(state.home) && !gateDevice());
  state.gateMaster.enabled = Boolean(sys.gate_remote_enabled);
  renderGateMaster();

  const list = document.getElementById("admin-system-list");
  clearNode(list);
  const rows = [
    ["家電連線", plain(ADAPTER_ZH, sys.ha_adapter_mode)],
    ["Telegram 通知", sys.telegram_mode === "live" ? "正式（會傳到手機）" : "只記錄，不傳出"],
    ["使用模式", sys.demo_mode ? "本機展示" : "正式"],
    ["不能用網頁登入的網路位址", (sys.web_blocked_cidrs || []).join(", ") || "無"],
    [
      "防止操作太頻繁",
      sys.rate_limit.window_seconds + " 秒內每人最多 " + sys.rate_limit.per_actor +
        " 次，全部合計 " + sys.rate_limit.global_limit + " 次",
    ],
  ];
  rows.forEach(([k, v]) => {
    const item = el("div", "kv-item");
    item.appendChild(el("span", "", k));
    item.appendChild(el("strong", "", v));
    list.appendChild(item);
  });
}

function renderAdminSessions(sessions) {
  const list = document.getElementById("admin-sessions-list");
  clearNode(list);
  if (!sessions || sessions.length === 0) {
    list.appendChild(el("p", "empty-hint", "尚無裝置連線紀錄"));
    return;
  }
  sessions.forEach((s) => {
    const row = el("div", "admin-row");
    const main = el("div", "admin-row-main");
    const isCurrent = state.user && state.user.session_id === s.id;
    main.appendChild(
      el("b", "", s.display_name + "（" + s.username + "）· " + s.device_label + (isCurrent ? "［目前裝置］" : ""))
    );
    main.appendChild(el("span", "", (s.active ? "生效中" : "已撤銷／失效") + " · 最近活動：" + taipeiTime(s.last_seen_at)));
    row.appendChild(main);

    if (s.active) {
      row.appendChild(
        actionButton("撤銷裝置", "btn-danger btn-sm", async () => {
          const res = await apiFetch("/api/admin/sessions/" + s.id + "/revoke", { method: "POST" });
          if (res.ok) {
            showToast("已撤銷「" + s.device_label + "」的登入權限");
            refreshAdminData();
          } else {
            showToast((res.data && res.data.message) || "撤銷失敗", true);
          }
        })
      );
    } else {
      row.appendChild(el("span", "status-pill off", "已撤銷"));
    }
    list.appendChild(row);
  });
}

function renderAdminNotifications(items) {
  const list = document.getElementById("admin-notifications-list");
  clearNode(list);
  if (!items || items.length === 0) {
    list.appendChild(el("p", "empty-hint", "尚無推播通知紀錄"));
    return;
  }
  items.forEach((n) => {
    const row = el("div", "admin-row");
    const main = el("div", "admin-row-main");
    main.appendChild(el("b", "", n.text));
    main.appendChild(
      el("span", "", taipeiTime(n.ts) + " · " + plain(EVENT_ZH, n.event_type) + " · 嘗試 " + n.attempts +
        " 次 · " + notifyCodeText(n.error_code))
    );
    row.appendChild(main);
    let label = n.delivered ? "已送達" : "失敗";
    if (n.error_code === "PENDING") label = "送出中";
    if (n.error_code === "MOCK_NOT_SENT") label = "模擬未送";
    row.appendChild(el("span", label === "失敗" ? "badge-fail" : "badge-ok", label));
    list.appendChild(row);
  });
}

function renderAdminAudit(logs) {
  const tbody = document.getElementById("admin-audit-tbody");
  clearNode(tbody);
  (logs || []).forEach((item) => {
    const tr = el("tr");
    const cell = (label, node) => {
      const td = el("td");
      td.dataset.label = label;
      td.appendChild(node);
      tr.appendChild(td);
    };
    const text = (label, v) => cell(label, el("span", "", v));
    text("時間", taipeiTime(item.ts));
    text("操作者", item.actor);
    text("身分", plain(ROLE_ZH, item.role));
    text("從哪裡", plain(CHANNEL_ZH, item.channel));
    text("設備", auditDeviceText(item.device_id));
    text("動作", plain(ACTION_ZH, item.action));
    const unsure = String(item.code).endsWith("UNKNOWN");
    cell(
      "結果",
      el("span", unsure ? "status-pill run" : item.ok ? "badge-ok" : "badge-fail", unsure ? "不明" : item.ok ? "成功" : "拒絕")
    );
    text("說明", plain(CODE_ZH, item.code));
    tbody.appendChild(tr);
  });
}

/* ============================================================================
   Event Wiring & Boot
   ============================================================================ */

function wireEvents() {
  document.getElementById("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const errBox = document.getElementById("login-error");
    errBox.classList.add("hidden");
    const username = document.getElementById("login-username").value.trim();
    const password = document.getElementById("login-password").value;
    const device_label = document.getElementById("login-device").value.trim() || "手機瀏覽器";
    const submitBtn = document.getElementById("login-submit");
    submitBtn.disabled = true;

    const res = await apiFetch("/api/auth/login", {
      method: "POST",
      body: { username, password, device_label },
    });
    submitBtn.disabled = false;

    if (!res.ok) {
      errBox.textContent = (res.data && res.data.message) || "登入失敗";
      errBox.classList.remove("hidden");
      return;
    }
    document.getElementById("login-password").value = "";
    await enterApp(res.data.user);
    ambient.triggerPulse(window.innerWidth * 0.5, window.innerHeight * 0.35, "home");
    showToast("歡迎回家，" + res.data.user.display_name);
  });

  document.getElementById("btn-logout").addEventListener("click", async () => {
    const res = await apiFetch("/api/auth/logout", { method: "POST" });
    if (!res.ok && res.status !== 401) {
      showToast("連不上主控板，登出結果不明", true);
      return;
    }
    handleLoggedOut("");
    showToast("已安全登出");
  });

  document.getElementById("btn-refresh").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.classList.remove("spinning");
    void btn.offsetWidth;
    btn.classList.add("spinning");
    setTimeout(() => btn.classList.remove("spinning"), 750);

    await refreshHomeState();
    if (state.activeTab === "admin" && state.user && state.user.role === "owner") {
      await refreshAdminData();
    }
    showToast(state.stale ? "同步失敗，連不上主控板" : "已同步", state.stale);
  });

  document.getElementById("tab-btn-control").addEventListener("click", () => switchTab("control"));
  document.getElementById("tab-btn-admin").addEventListener("click", () => switchTab("admin"));

  bindGateHoldButton(document.getElementById("btn-gate-hold"));
  document.getElementById("btn-gate-send").addEventListener("click", sendGate);
  document.getElementById("btn-gate-cancel").addEventListener("click", () => {
    disarmGate();
    renderHome();
  });

  document.getElementById("btn-toggle-gate-master").addEventListener("click", toggleGateMaster);

  // iPhone 從背景回來：舊資料先當作不可信，再抓新的
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || !state.user || !state.home) return;
    if (Date.now() - state.lastOkAt > STALE_MS) {
      state.stale = true;
      renderHome();
    }
    refreshHomeState();
  });
}

function tickSecond() {
  if (!state.user || !state.home) return;
  if (!state.stale && Date.now() - state.lastOkAt > STALE_MS) {
    state.stale = true;
    renderHome();
  } else if (gateDevice()) {
    renderGateCard();
    renderSummaryStrip();
  }
}

async function boot() {
  ambient.init();
  updateClock();
  state.clockTimer = setInterval(updateClock, 15000);
  setInterval(tickSecond, 1000);

  wireEvents();
  await loadDemoHints();
  const meRes = await apiFetch("/api/auth/me");
  if (meRes.ok && meRes.data && meRes.data.user) {
    await enterApp(meRes.data.user);
  } else {
    showLoginView(meRes.status === 0 ? "連不上主控板" : "");
  }
}

document.addEventListener("DOMContentLoaded", boot);
