/* 暗房分格试条计时器前端（无框架，原生 JS）。
 *
 * 关键约定：
 * - 每次操作生成一个 client_token（crypto.randomUUID），
 *   网络抖动重试或用户重复点击都带同一个 token，服务器只记一次；
 * - 每 1 秒拉一次 /api/state，服务器返回受理时刻与现算结果；
 *   两次轮询之间用本地时钟做平滑倒计时（本地时钟仅用于显示，不参与记账）。
 */
"use strict";

const OP_LABEL = {
  light_on: "开灯",
  light_off: "关灯",
  cover: "盖住",
  uncover: "露出",
};

const els = {
  setupView: document.getElementById("setup-view"),
  dashView: document.getElementById("dash-view"),
  cellCount: document.getElementById("cell-count"),
  buildForm: document.getElementById("build-form"),
  targetFields: document.getElementById("target-fields"),
  saveStrip: document.getElementById("save-strip"),
  setupMsg: document.getElementById("setup-msg"),
  lamp: document.getElementById("lamp"),
  btnLight: document.getElementById("btn-light"),
  advice: document.getElementById("advice"),
  cells: document.getElementById("cells"),
  eventLog: document.getElementById("event-log"),
  btnReset: document.getElementById("btn-reset"),
  toast: document.getElementById("toast"),
  clock: document.getElementById("clock"),
  developView: document.getElementById("develop-view"),
  devCurrent: document.getElementById("dev-current"),
  devReplan: document.getElementById("dev-replan"),
  devSummary: document.getElementById("dev-summary"),
  devBanner: document.getElementById("dev-banner"),
  devLabel: document.getElementById("dev-label"),
  devDevSec: document.getElementById("dev-dev-sec"),
  devStopSec: document.getElementById("dev-stop-sec"),
  devEarliest: document.getElementById("dev-earliest"),
  devLatest: document.getElementById("dev-latest"),
  devAdd: document.getElementById("dev-add"),
  devFormMsg: document.getElementById("dev-form-msg"),
  devRows: document.getElementById("dev-rows"),
};

let lastState = null;
let lastFetchAt = 0; // 收到状态时的本地 epoch（毫秒）
let inflight = false;

// ---------------- 工具 ----------------
function newToken() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return "tok-" + Date.now() + "-" + Math.random().toString(16).slice(2);
}

function effectiveServerNow() {
  if (!lastState) return Date.now() / 1000;
  return lastState.server_time + (Date.now() - lastFetchAt) / 1000;
}

function fmtSec(s) {
  if (!isFinite(s)) return "—";
  if (s < 10) return s.toFixed(1) + " 秒";
  return s.toFixed(0) + " 秒";
}

function fmtClock(ts) {
  const d = new Date(ts * 1000);
  const p = (n, l = 2) => String(n).padStart(l, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(
    d.getMilliseconds(),
    3
  )}`;
}

let toastTimer = null;
function toast(msg) {
  els.toast.textContent = msg;
  els.toast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 3500);
}

async function api(path, options) {
  // 网络错误时用同一个 token 重试一次，保证幂等重发
  try {
    const res = await fetch(path, options);
    return await res.json();
  } catch (e) {
    await new Promise((r) => setTimeout(r, 500));
    const res = await fetch(path, options);
    return await res.json();
  }
}

// ---------------- 开晒设置 ----------------
function buildTargetFields(count, values) {
  els.targetFields.innerHTML = "";
  for (let i = 0; i < count; i++) {
    const label = document.createElement("label");
    label.textContent = `第 ${i + 1} 格目标秒数`;
    const input = document.createElement("input");
    input.type = "number";
    input.min = "0.1";
    input.step = "0.5";
    input.required = true;
    input.value = values && values[i] != null ? values[i] : (i + 1) * 5;
    input.dataset.index = i;
    label.appendChild(input);
    els.targetFields.appendChild(label);
  }
}

els.buildForm.addEventListener("click", () => {
  const n = parseInt(els.cellCount.value, 10);
  if (!Number.isInteger(n) || n < 2 || n > 8) {
    els.setupMsg.textContent = "格数必须是 2~8 的整数";
    return;
  }
  els.setupMsg.textContent = "";
  buildTargetFields(n);
});

els.saveStrip.addEventListener("click", async () => {
  const inputs = [...els.targetFields.querySelectorAll("input")];
  if (inputs.length < 2) {
    els.setupMsg.textContent = "请先生成格表";
    return;
  }
  const target_seconds = inputs.map((inp) => parseFloat(inp.value));
  if (target_seconds.some((v) => !isFinite(v) || v <= 0)) {
    els.setupMsg.textContent = "每格都要填正数秒";
    return;
  }
  els.saveStrip.disabled = true;
  try {
    const body = JSON.stringify({ target_seconds });
    const data = await api("/api/strip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
    });
    if (data.error) {
      els.setupMsg.textContent = data.error;
      return;
    }
    applyState(data);
  } catch (e) {
    els.setupMsg.textContent = "保存失败：" + e;
  } finally {
    els.saveStrip.disabled = false;
  }
});

// ---------------- 操作上报 ----------------
async function postEvent(op, cellIndex = null) {
  if (inflight) {
    toast("上一条操作还在提交，请稍候");
    return;
  }
  inflight = true;
  const token = newToken();
  const payload = { op, client_token: token };
  if (cellIndex != null) payload.cell_index = cellIndex;
  try {
    const data = await api("/api/events", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (data.error) {
      toast(data.error);
      return;
    }
    if (data.duplicate) toast("服务器提示：该操作已记过，未重复入账");
    applyState(data.state);
  } catch (e) {
    toast("操作提交失败：" + e + "（可再点一次，服务器按令牌去重）");
  } finally {
    inflight = false;
  }
}

els.btnLight.addEventListener("click", () => {
  if (!lastState) return;
  postEvent(lastState.light_on ? "light_off" : "light_on");
});

els.btnReset.addEventListener("click", () => {
  if (!confirm("确定重置？将清空全部灯/遮板操作记录，并回到开晒设置。")) return;
  const values = lastState ? lastState.cells.map((c) => c.target_seconds) : null;
  const count = lastState ? lastState.cell_count : 4;
  els.cellCount.value = count;
  buildTargetFields(count, values);
  els.setupView.classList.remove("hidden");
  els.dashView.classList.add("hidden");
  els.developView.classList.add("hidden");
  window.scrollTo(0, 0);
});

// ---------------- 渲染 ----------------
function applyState(state) {
  lastState = state;
  lastFetchAt = Date.now();

  if (!state.configured) {
    els.setupView.classList.remove("hidden");
    els.dashView.classList.add("hidden");
    els.developView.classList.add("hidden");
    if (!els.targetFields.children.length) buildTargetFields(4);
    return;
  }
  els.setupView.classList.add("hidden");
  els.dashView.classList.remove("hidden");
  els.developView.classList.remove("hidden");
  renderDash();
  renderDeveloping();
}

function renderDash() {
  const state = lastState;
  const now = effectiveServerNow();

  // 安全灯
  els.lamp.textContent = state.light_on ? "灯亮" : "灯灭";
  els.lamp.classList.toggle("on", state.light_on);
  els.lamp.classList.toggle("off", !state.light_on);
  els.btnLight.textContent = state.light_on ? "关灯" : "开灯";
  els.clock.textContent = "服务器 " + fmtClock(now);

  // 格卡片
  els.cells.innerHTML = "";
  for (const c of state.cells) {
    // 轮询间隔内本地平滑补算（仅显示用）
    let exposed = c.exposed_seconds;
    if (state.light_on && c.uncovered) {
      exposed += Math.max(0, now - state.server_time);
    }
    const over = Math.max(0, exposed - c.target_seconds);
    const reached = exposed + 1e-9 >= c.target_seconds;

    const card = document.createElement("div");
    card.className =
      "cell" + (over > 0.05 ? " over" : reached ? " reached" : "");

    const h = document.createElement("h3");
    h.innerHTML = `<span>第 ${c.index + 1} 格</span>`;
    const badge = document.createElement("span");
    badge.className = "badge " + (c.uncovered ? "exposed" : "covered");
    badge.textContent = c.uncovered ? "露出中" : "已盖住";
    h.appendChild(badge);
    card.appendChild(h);

    const rows = [
      ["目标", fmtSec(c.target_seconds)],
      ["已曝", fmtSec(exposed)],
      [
        over > 0.05 ? "多曝" : "还差",
        fmtSec(over > 0.05 ? over : c.target_seconds - exposed),
      ],
    ];
    for (const [k, v] of rows) {
      const div = document.createElement("div");
      div.className = "metric";
      if (k === "多曝") div.classList.add("over-line");
      if (k === "还差" && reached) div.classList.add("done-line");
      div.innerHTML = `<span>${k}</span><b>${v}</b>`;
      card.appendChild(div);
    }

    const actions = document.createElement("div");
    actions.className = "actions";
    const btn = document.createElement("button");
    btn.textContent = c.uncovered ? "盖住此格" : "露出此格";
    btn.addEventListener("click", () =>
      postEvent(c.uncovered ? "cover" : "uncover", c.index)
    );
    actions.appendChild(btn);
    card.appendChild(actions);
    els.cells.appendChild(card);
  }

  // 盖板建议（本地平滑倒计时）
  const advice = state.next_cover;
  if (!advice) {
    els.advice.classList.add("hidden");
  } else {
    const remain = Math.max(0, advice.due_at - now);
    const names = advice.cells.map((i) => `第 ${i + 1} 格`).join("、");
    const due = remain <= 0.05;
    els.advice.classList.remove("hidden");
    els.advice.classList.toggle("due", due);
    els.advice.innerHTML = due
      ? `<span class="cells-names">${names}</span> 已到点，请立即一起盖上！`
      : `<span class="cells-names">${names}</span> 将最先到点，` +
        `<span class="countdown">${remain.toFixed(1)} 秒</span> 后一起盖上`;
  }

  // 流水
  els.eventLog.innerHTML = "";
  for (const ev of state.events) {
    const li = document.createElement("li");
    const name =
      ev.cell_index == null
        ? OP_LABEL[ev.op]
        : `${OP_LABEL[ev.op]} 第 ${ev.cell_index + 1} 格`;
    li.textContent = `${fmtClock(ev.server_ts)}　${name}`;
    els.eventLog.appendChild(li);
  }
}

// ---------------- 冲洗排单 ----------------
function parseIntInput(input, name, { min = 0, positive = false } = {}) {
  const raw = input.value.trim();
  if (!/^-?\d+$/.test(raw)) {
    throw new Error(`${name}必须是整数`);
  }
  const v = parseInt(raw, 10);
  if (positive ? v <= 0 : v < 0) {
    throw new Error(`${name}${positive ? "必须是正整数" : "不能为负"}`);
  }
  if (v < min) throw new Error(`${name}不能小于 ${min}`);
  return v;
}

async function devCall(path, options) {
  try {
    const res = await fetch(path, options);
    const data = await res.json();
    if (data.error) {
      toast(data.error);
      return null;
    }
    applyState(data);
    return data;
  } catch (e) {
    toast("请求失败：" + e);
    return null;
  }
}

function postJson(path, body) {
  return devCall(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

els.devAdd.addEventListener("click", async () => {
  els.devFormMsg.textContent = "";
  let body;
  try {
    const label = els.devLabel.value.trim();
    if (!label) throw new Error("请填写条号");
    body = {
      label,
      dev_seconds: parseIntInput(els.devDevSec, "显影时长", { positive: true }),
      stop_seconds: parseIntInput(els.devStopSec, "停显时长", { positive: true }),
      earliest: parseIntInput(els.devEarliest, "最早可入显影时刻"),
      latest_leave: parseIntInput(els.devLatest, "最晚须离停显时刻"),
    };
    if (body.latest_leave < body.earliest) {
      throw new Error("最晚须离停显时刻不能早于最早可入显影时刻");
    }
  } catch (e) {
    els.devFormMsg.textContent = e.message;
    return;
  }
  const data = await postJson("/api/develop/strips", body);
  if (data) {
    els.devLabel.value = "";
    toast(`试条 ${body.label} 已加入本批，请填当前秒数后重排`);
  }
});

els.devReplan.addEventListener("click", async () => {
  let current_second;
  try {
    current_second = parseIntInput(els.devCurrent, "当前秒数");
  } catch (e) {
    toast(e.message);
    return;
  }
  await postJson("/api/develop/plan", { current_second });
});

async function registerStrip(strip) {
  const input = prompt(
    `登记试条 ${strip.label} 的实际入显影秒数（整数，>= ${Math.max(
      strip.earliest,
      0
    )}）：`,
    String(lastState.developing.current_second)
  );
  if (input === null) return;
  if (!/^\d+$/.test(input.trim())) {
    toast("实际入盘秒数必须是非负整数");
    return;
  }
  await postJson(`/api/develop/strips/${strip.id}/register`, {
    actual_enter: parseInt(input.trim(), 10),
  });
}

async function removeStrip(strip) {
  if (!confirm(`确定撤下尚未入盘的试条 ${strip.label}？`)) return;
  await devCall(`/api/develop/strips/${strip.id}`, { method: "DELETE" });
}

function renderDeveloping() {
  const dev = lastState.developing;

  // 汇总条
  const parts = [
    `共 ${dev.strips.length}/${dev.max_strips} 条`,
    `已登记 ${dev.registered_count} 条`,
    `待排 ${dev.pending_count} 条`,
  ];
  if (dev.makespan != null) parts.push(`整批结束于第 ${dev.makespan} 秒`);
  els.devSummary.textContent = parts.join("　");

  // 无解 / 正常提示横幅
  if (dev.strips.length === 0) {
    els.devBanner.classList.add("hidden");
  } else if (!dev.feasible) {
    els.devBanner.classList.remove("hidden");
    els.devBanner.classList.add("due");
    els.devBanner.textContent =
      "无解：按当前秒数与已登记占用，剩余试条排不开。旧排单已撤下，" +
      "已登记的入盘时刻保留；可撤下试条或换一个更早的当前秒数重排。";
  } else if (dev.scheduled_count > 0) {
    els.devBanner.classList.remove("hidden", "due");
    els.devBanner.textContent =
      `已按第 ${dev.current_second} 秒排出最早结束方案（入盘 / 换盘 / 离盘时刻见下表）。` +
      "入显影后请登记实际入盘秒数，系统会固定该条占用并给其余试条重排。";
  } else if (dev.registered_count > 0 && dev.pending_count === 0) {
    els.devBanner.classList.remove("hidden", "due");
    els.devBanner.textContent = "本批试条均已登记入盘，排单结束。";
  } else {
    els.devBanner.classList.add("hidden");
  }

  // 表格
  els.devRows.innerHTML = "";
  for (const s of dev.strips) {
    const tr = document.createElement("tr");
    if (s.registered) tr.classList.add("registered");
    else if (!("enter_dev" in s)) tr.classList.add("unscheduled");

    const td = (text) => {
      const cell = document.createElement("td");
      cell.textContent = text;
      return cell;
    };
    tr.appendChild(td(s.label));
    tr.appendChild(td(`${s.dev_seconds} / ${s.stop_seconds}`));
    tr.appendChild(td(`${s.earliest} / ${s.latest_leave}`));
    tr.appendChild(td("enter_dev" in s ? String(s.enter_dev) : "—"));
    tr.appendChild(td("enter_stop" in s ? String(s.enter_stop) : "—"));
    tr.appendChild(td("leave_stop" in s ? String(s.leave_stop) : "—"));

    const actionTd = document.createElement("td");
    if (s.registered) {
      const badge = document.createElement("span");
      badge.className = "badge exposed";
      badge.textContent = `已登记（第 ${s.actual_enter} 秒入盘）`;
      actionTd.appendChild(badge);
    } else {
      const regBtn = document.createElement("button");
      regBtn.textContent = "登记入盘";
      regBtn.disabled = !("enter_dev" in s);
      regBtn.addEventListener("click", () => registerStrip(s));
      const delBtn = document.createElement("button");
      delBtn.textContent = "撤下";
      delBtn.addEventListener("click", () => removeStrip(s));
      actionTd.appendChild(regBtn);
      actionTd.appendChild(delBtn);
      if (!("enter_dev" in s)) {
        const note = document.createElement("span");
        note.className = "hint";
        note.textContent = " 待重排";
        actionTd.appendChild(note);
      }
    }
    tr.appendChild(actionTd);
    els.devRows.appendChild(tr);
  }
}

// ---------------- 轮询与本地心跳 ----------------
async function poll() {
  try {
    const res = await fetch("/api/state");
    const state = await res.json();
    applyState(state);
  } catch (e) {
    // 网络断了保留旧画面，本地倒计时继续
  }
}

setInterval(poll, 1000);
setInterval(() => {
  if (lastState && lastState.configured) renderDash();
}, 200);

// 初始化
buildTargetFields(4);
poll();
