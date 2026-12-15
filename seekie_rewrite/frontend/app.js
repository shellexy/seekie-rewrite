/* seekie-rewrite 前端：原生 JS 无构建，调用同源本地服务（HTTP + SSE）。 */
"use strict";

const $ = (id) => document.getElementById(id);
const els = {
  sessionList: $("sessionList"),
  newSessionBtn: $("newSessionBtn"),
  settingsBtn: $("settingsBtn"),
  rewriteView: $("rewriteView"),
  settingsView: $("settingsView"),
  backBtn: $("backBtn"),
  streamStatus: $("streamStatus"),
  tocBtn: $("tocBtn"),
  tocPanel: $("tocPanel"),
  tocList: $("tocList"),
  tocExportBtn: $("tocExportBtn"),
  cardFlow: $("cardFlow"),
  completedCards: $("completedCards"),
  streamingCards: $("streamingCards"),
  emptyState: $("emptyState"),
  composer: $("composer"),
  inputBox: $("inputBox"),
  modelSelect: $("modelSelect"),
  tempSelect: $("tempSelect"),
  topPSelect: $("topPSelect"),
  presetSelect: $("presetSelect"),
  editPresetBtn: $("editPresetBtn"),
  rewriteBtn: $("rewriteBtn"),
  rewriteBtnText: $("rewriteBtnText"),
  providerList: $("providerList"),
  addProviderBtn: $("addProviderBtn"),
  providerName: $("providerName"),
  providerBase: $("providerBase"),
  providerKey: $("providerKey"),
  toggleKeyBtn: $("toggleKeyBtn"),
  providerModels: $("providerModels"),
  savedTip: $("savedTip"),
  presetList: $("presetList"),
  addPresetBtn: $("addPresetBtn"),
  presetModal: $("presetModal"),
  presetEditName: $("presetEditName"),
  presetEditPrompt: $("presetEditPrompt"),
  presetSaveBtn: $("presetSaveBtn"),
  presetCancelBtn: $("presetCancelBtn"),
  toast: $("toast"),
};

let config = null;
let sessions = [];
let currentSessionId = null;
let currentTurns = [];
// 各会话在切换时的主界面滚动位置（仅页面存活期；切走前保存、切回时恢复，从没看过则落到最后一卡）
const sessionScroll = new Map();
// 并发重写任务：key -> {sessionId, abortCtrl, jobId, stopRequested, card, statusEl, stopBtn, progress}
const activeJobs = new Map();
let jobSeq = 0;
let settingsProviderId = null;
let saveTimer = null;
let toastTimer = null;

const MODEL_SEP = "\u0001";

/* ---------------- 基础工具 ---------------- */

function toast(msg) {
  els.toast.textContent = msg;
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 2600);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `请求失败（HTTP ${res.status}）`);
  return data;
}

function escNum(x) {
  const n = Number(x);
  return Number.isFinite(n) ? String(parseFloat(n.toFixed(2))) : String(x);
}

function parseDate(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

function fmtDateTime(iso) {
  const d = parseDate(iso);
  if (!d) return "";
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const now = new Date();
  if (d.getFullYear() === now.getFullYear()) return `${d.getMonth() + 1}月${d.getDate()}日 ${hh}:${mm}`;
  return `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日 ${hh}:${mm}`;
}

function fmtElapsed(ms) {
  if (ms == null || Number.isNaN(Number(ms))) return "";
  return ` · 用时 ${(Number(ms) / 1000).toFixed(1)} 秒`;
}

function genId(prefix) {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function pywebviewApi() {
  return (window.pywebview && window.pywebview.api) || null;
}

function saveSelectionRanges() {
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount) return null;
  const ranges = [];
  for (let i = 0; i < sel.rangeCount; i++) ranges.push(sel.getRangeAt(i).cloneRange());
  return ranges;
}

function restoreSelectionRanges(ranges) {
  if (!ranges) return;
  const sel = window.getSelection();
  if (!sel) return;
  sel.removeAllRanges();
  ranges.forEach((r) => sel.addRange(r));
}

// 复制：优先走桌面端原生剪贴板桥接（Qt 后端下 navigator.clipboard 会触发
// pywebview 权限回调的 TypeError bug）；桥接不可用时才用 execCommand / 浏览器 API 兜底。
async function copyText(text, successMsg) {
  const apiObj = pywebviewApi();
  const hasBridge = !!(apiObj && typeof apiObj.clipboard_write === "function");
  if (hasBridge) {
    try {
      const r = await apiObj.clipboard_write(text);
      if (r && r.ok) {
        if (successMsg) toast(successMsg);
        return true;
      }
    } catch { /* 继续走兜底 */ }
  }
  const savedRanges = saveSelectionRanges();
  let ok = false;
  const ta = el("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  try {
    ta.focus();
    ta.select();
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  ta.remove();
  restoreSelectionRanges(savedRanges);
  if (ok) {
    if (successMsg) toast(successMsg);
    return true;
  }
  if (!hasBridge) {
    try {
      await navigator.clipboard.writeText(text);
      if (successMsg) toast(successMsg);
      return true;
    } catch { /* 落到失败提示 */ }
  }
  toast("复制失败：无法写入系统剪贴板，请重试。");
  return false;
}

// 读取系统剪贴板文本；桥接存在但失败时直接返回失败，不再试 navigator.clipboard（避免 Qt 权限 bug）
async function readClipboardText() {
  const apiObj = pywebviewApi();
  if (apiObj && typeof apiObj.clipboard_read === "function") {
    try {
      const r = await apiObj.clipboard_read();
      if (r && r.ok) return { ok: true, text: r.text || "" };
    } catch { /* 返回失败 */ }
    return { ok: false, text: "" };
  }
  try {
    const text = await navigator.clipboard.readText();
    return { ok: true, text };
  } catch {
    return { ok: false, text: "" };
  }
}

/* ---------------- 通用右键菜单 ---------------- */

let ctxMenuEl = null;

function closeContextMenu() {
  if (ctxMenuEl) {
    ctxMenuEl.remove();
    ctxMenuEl = null;
  }
}

// items: [{label, disabled?, onClick} | "separator"]
function showContextMenu(x, y, items) {
  closeContextMenu();
  const menu = el("div", "ctx-menu");
  for (const item of items) {
    if (item === "separator") {
      menu.appendChild(el("div", "ctx-sep"));
      continue;
    }
    const b = el("button", "", item.label);
    b.type = "button";
    b.disabled = !!item.disabled;
    b.addEventListener("click", () => {
      closeContextMenu();
      if (item.onClick) item.onClick();
    });
    menu.appendChild(b);
  }
  document.body.appendChild(menu);
  ctxMenuEl = menu;
  // 夹紧到视口内，避免菜单溢出右/下边缘
  const r = menu.getBoundingClientRect();
  const left = Math.max(4, Math.min(x, window.innerWidth - r.width - 4));
  const top = Math.max(4, Math.min(y, window.innerHeight - r.height - 4));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
}

document.addEventListener("click", (e) => {
  // 右键释放也会产生 click（button=2），必须忽略，否则右键菜单刚显示就被关掉
  if (e.button !== 0) return;
  if (ctxMenuEl && !ctxMenuEl.contains(e.target)) closeContextMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeContextMenu();
});
window.addEventListener("resize", closeContextMenu);

// 卡片栏右键菜单：复制选中 / 复制整栏 / 全选整栏。
// 监听绑在整个栏容器（含文字下方的空白区），否则栏高大于文字时点空区无菜单；
// 并记住栏内最近一次选区，某些引擎右键会收起选区，仍能复制选中部分。
let lastPaneSelection = null; // {body, text}

function rememberPaneSelection(body) {
  const sel = window.getSelection();
  if (sel && sel.rangeCount && !sel.isCollapsed && sel.anchorNode && body.contains(sel.anchorNode)) {
    lastPaneSelection = { body, text: sel.toString() };
  }
}

function attachPaneContextMenu(paneEl, body, getAllText, copyAllLabel) {
  body.addEventListener("mouseup", () => rememberPaneSelection(body));
  body.addEventListener("keyup", () => rememberPaneSelection(body));
  paneEl.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    const sel = window.getSelection();
    let selected = "";
    if (sel && sel.rangeCount && sel.anchorNode && body.contains(sel.anchorNode)) {
      selected = sel.toString();
    }
    if (!selected && lastPaneSelection && lastPaneSelection.body === body) {
      selected = lastPaneSelection.text;
    }
    showContextMenu(e.clientX, e.clientY, [
      {
        label: copyAllLabel,
        disabled: !getAllText(),
        onClick: () => copyText(getAllText(), `已复制${copyAllLabel.replace("复制", "")}`),
      },
      {
        label: "复制选中文本",
        disabled: !selected,
        onClick: () => copyText(selected, "已复制选中文本"),
      },
      "separator",
      {
        label: "全选该栏",
        onClick: () => {
          const s = window.getSelection();
          const range = document.createRange();
          range.selectNodeContents(body);
          s.removeAllRanges();
          s.addRange(range);
        },
      },
    ]);
  });
}

/* 输入框高度自适应：按 scrollHeight 撑高，超过上限（CSS max-height 38vh）后内部滚动 */
function autoGrowInput() {
  const ta = els.inputBox;
  if (!ta) return;
  ta.style.height = "auto";
  const minH = 60; // 与 CSS #inputBox min-height 一致（默认高度减少约 1/4）
  const maxH = Math.max(minH, Math.floor(window.innerHeight * 0.38));
  ta.style.height = `${Math.min(Math.max(ta.scrollHeight, minH), maxH)}px`;
}

/* ---------------- 配置与参数控件 ---------------- */

function modelValue(providerId, model) {
  return providerId + MODEL_SEP + model;
}

function parseModelValue(v) {
  if (!v || !v.includes(MODEL_SEP)) return null;
  const [providerId, model] = v.split(MODEL_SEP);
  return { providerId, model };
}

function rebuildModelSelect() {
  const prev = els.modelSelect.value;
  const sel = parseModelValue(prev) || {
    providerId: config && config.selected_provider_id,
    model: config && config.selected_model,
  };
  els.modelSelect.innerHTML = "";
  let hasAny = false;
  let found = false;
  for (const p of config.providers || []) {
    const group = document.createElement("optgroup");
    group.label = p.name || "服务";
    const models = p.models || [];
    if (!models.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "（未配置模型）";
      opt.disabled = true;
      group.appendChild(opt);
    }
    for (const m of models) {
      hasAny = true;
      const opt = document.createElement("option");
      opt.value = modelValue(p.id, m);
      opt.textContent = m;
      if (sel && sel.providerId === p.id && sel.model === m) found = true;
      group.appendChild(opt);
    }
    els.modelSelect.appendChild(group);
  }
  if (!hasAny) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "（请先在模型设置中添加模型）";
    opt.disabled = true;
    els.modelSelect.prepend(opt);
    return;
  }
  if (found) els.modelSelect.value = modelValue(sel.providerId, sel.model);
}

function rebuildPresetSelect() {
  const idx = els.presetSelect.selectedIndex;
  els.presetSelect.innerHTML = "";
  (config.presets || []).forEach((p, i) => {
    const opt = document.createElement("option");
    opt.value = String(i);
    opt.textContent = p.name;
    els.presetSelect.appendChild(opt);
  });
  if (idx >= 0 && idx < (config.presets || []).length) els.presetSelect.selectedIndex = idx;
}

function selectedPreset() {
  const presets = config.presets || [];
  const i = Number(els.presetSelect.value || 0);
  return presets[i] || presets[0] || { name: "", prompt: "" };
}

function presetOfTurn(turn) {
  if (!turn.prompt) return "";
  const hit = (config.presets || []).find((p) => p.prompt === turn.prompt);
  return hit ? hit.name : "";
}

function setSelectByNumber(selectEl, value, fallback) {
  const target = Number(value);
  for (const o of selectEl.options) {
    if (Number.isFinite(target) && Math.abs(parseFloat(o.value) - target) < 1e-9) {
      selectEl.value = o.value;
      return;
    }
  }
  selectEl.value = String(fallback);
}

function buildParamSelects() {
  els.tempSelect.innerHTML = "";
  for (let t = 0; t <= 2.001; t += 0.1) {
    const opt = document.createElement("option");
    opt.value = t.toFixed(1);
    opt.textContent = `温度： ${t.toFixed(1)}`;
    els.tempSelect.appendChild(opt);
  }
  setSelectByNumber(els.tempSelect, config.default_temp ?? 1.0, "1.0");

  els.topPSelect.innerHTML = "";
  const topPValues = [
    "0.1", "0.2", "0.3", "0.4", "0.5", "0.6", "0.7", "0.8",
    "0.85", "0.9", "0.95", "1.0", "1.1", "1.2", "1.3", "1.4", "1.5",
  ];
  for (const v of topPValues) {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = `Top_p： ${v}`;
    els.topPSelect.appendChild(opt);
  }
  setSelectByNumber(els.topPSelect, config.default_top_p ?? 0.9, "0.9");
}

async function persistConfigNow() {
  if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
  const saved = await api("/api/config", { method: "PUT", body: JSON.stringify(config) });
  config = saved;
  const d = new Date();
  els.savedTip.textContent = `已保存 ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:${String(d.getSeconds()).padStart(2, "0")}`;
  rebuildModelSelect();
  rebuildPresetSelect();
  return saved;
}

function persistConfigDebounced() {
  els.savedTip.textContent = "保存中…";
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    persistConfigNow().catch((e) => { els.savedTip.textContent = ""; toast(`保存配置失败：${e.message}`); });
  }, 450);
}

/* ---------------- 会话列表 ---------------- */

function closeSessionMenus() {
  document.querySelectorAll(".session-menu").forEach((m) => m.remove());
}

async function refreshSessions() {
  const data = await api("/api/sessions");
  sessions = data.sessions || [];
  renderSessions();
}

function renderSessions() {
  els.sessionList.innerHTML = "";
  for (const s of sessions) {
    const item = el("div", "session-item" + (s.id === currentSessionId ? " active" : ""));
    item.dataset.sessionId = s.id;

    const titleEl = el("div", "s-title", s.title || "新会话");
    titleEl.title = s.title || "";
    const preview = el("div", "s-preview", s.preview ? `重写： ${s.preview}` : "暂无重写记录");
    const time = el("div", "s-time", fmtDateTime(s.updated_at));
    item.append(titleEl, preview, time);

    const menuBtn = el("button", "s-menu-btn", "⋯");
    menuBtn.type = "button";
    menuBtn.title = "会话操作";
    menuBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const already = item.querySelector(".session-menu");
      closeSessionMenus();
      if (already) return;
      const menu = el("div", "session-menu");
      const renameBtn = el("button", "", "重命名");
      const delBtn = el("button", "danger", "删除会话");
      renameBtn.addEventListener("click", () => { closeSessionMenus(); startRename(item, s, titleEl); });
      delBtn.addEventListener("click", async () => {
        closeSessionMenus();
        if (!confirm(`确定删除会话「${s.title || "新会话"}」？该会话的卡片将不再显示（log.jsonl 历史语料不会被删除）。`)) return;
        try {
          await api(`/api/sessions/${s.id}`, { method: "DELETE" });
          await refreshSessions();
          if (currentSessionId === s.id) {
            if (sessions.length) await selectSession(sessions[0].id);
            else await createAndSelectSession();
          }
        } catch (err) { toast(`删除会话失败：${err.message}`); }
      });
      menu.append(renameBtn, delBtn);
      item.appendChild(menu);
    });
    item.appendChild(menuBtn);

    item.addEventListener("click", (e) => {
      if (e.target.closest(".session-menu") || e.target.closest(".rename-input") || e.target.closest(".s-menu-btn")) return;
      selectSession(s.id).catch((err) => toast(err.message));
    });
    els.sessionList.appendChild(item);
  }
}

function startRename(item, session, titleEl) {
  if (item.querySelector(".rename-input")) return;
  const input = el("input", "rename-input");
  input.value = session.title || "";
  titleEl.replaceWith(input);
  input.focus();
  input.select();
  let done = false;
  const commit = async (save) => {
    if (done) return;
    done = true;
    if (save) {
      const name = input.value.trim();
      if (name && name !== session.title) {
        try {
          await api(`/api/sessions/${session.id}`, {
            method: "PATCH",
            body: JSON.stringify({ title: name }),
          });
          await refreshSessions();
          syncHeader();
          return;
        } catch (err) { toast(`重命名失败：${err.message}`); }
      }
    }
    renderSessions();
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") commit(true);
    else if (e.key === "Escape") commit(false);
    e.stopPropagation();
  });
  input.addEventListener("click", (e) => e.stopPropagation());
  input.addEventListener("blur", () => commit(true));
}

const BASE_WINDOW_TITLE = "seekie-rewrite";
const SETTINGS_WINDOW_TITLE = "模型设置 - seekie-rewrite";
let lastWindowTitle = BASE_WINDOW_TITLE;

function applyWindowTitle(text) {
  lastWindowTitle = text;
  document.title = text;
  const apiObj = window.pywebview && window.pywebview.api;
  if (apiObj && typeof apiObj.set_window_title === "function") {
    Promise.resolve(apiObj.set_window_title(text)).catch(() => {});
  }
}

function syncHeader() {
  // 页内不再显示标题：会话标题同步到窗口标题栏（默认「新会话」不算有标题内容，保持基础标题）
  const sess = sessions.find((s) => s.id === currentSessionId);
  const title = sess ? (sess.title || "").trim() : "";
  applyWindowTitle(title && title !== "新会话" ? `${title} - seekie-rewrite` : BASE_WINDOW_TITLE);
}

window.addEventListener("pywebviewready", () => {
  // 桥接就绪时把当前标题补推一次原生窗口（页面打开早期可能尚无桥接）
  const apiObj = window.pywebview && window.pywebview.api;
  if (apiObj && typeof apiObj.set_window_title === "function") {
    Promise.resolve(apiObj.set_window_title(lastWindowTitle)).catch(() => {});
  }
});

async function createAndSelectSession() {
  const sess = await api("/api/sessions", {
    method: "POST",
    body: JSON.stringify({ title: "新会话", preset_name: selectedPreset().name }),
  });
  sessions.unshift(sess);
  await selectSession(sess.id);
  await refreshSessions();
  els.inputBox.focus();
  return sess;
}

async function selectSession(id) {
  // 先记住离开的会话当前滚到哪儿，切回时再恢复；贴顶临时补足随会话切换收起
  if (currentSessionId) sessionScroll.set(currentSessionId, els.cardFlow.scrollTop);
  clearMetaAlignPad();
  currentSessionId = id;
  showRewriteView();
  // 若该会话存有预设名且下拉中存在，同步到预设选择
  const sess = sessions.find((s) => s.id === id);
  if (sess && sess.preset_name) {
    const idx = (config.presets || []).findIndex((p) => p.name === sess.preset_name);
    if (idx >= 0) els.presetSelect.selectedIndex = idx;
  }
  renderSessions();
  syncHeader();
  await loadTurns();
  renderStreamingCards();
  // 恢复该会话上次离开时的滚动位置；从未访问过（或启动时首个会话）则直接落到最后一卡。
  // 若保存的位置是靠流尾临时空白才可达的 meta 贴顶位，补足后再恢复
  if (currentSessionId === id) {
    const flow = els.cardFlow;
    const hasSaved = sessionScroll.has(id);
    const target = hasSaved ? sessionScroll.get(id) || 0 : flow.scrollHeight;
    flow.scrollTop = target;
    if (hasSaved) {
      const maxScroll = flow.scrollHeight - flow.clientHeight;
      if (target > maxScroll + 1) {
        applyMetaAlignPad(target - maxScroll);
        flow.scrollTop = target;
      }
    }
  }
}

document.addEventListener("click", (e) => {
  if (!e.target.closest(".session-item")) closeSessionMenus();
});

/* ---------------- 轮次卡片 ---------------- */

function actionButton(label, onClick, danger = false) {
  const b = el("button", "action-btn" + (danger ? " danger" : ""), label);
  b.type = "button";
  b.addEventListener("click", onClick);
  return b;
}

function fmtCount(n) {
  return `${Number(n || 0).toLocaleString()} 字`;
}

// 切块分组范围：按原分隔线的边界切分（每个重写块结束处、最后一个 span 除外），
// 透传块并入其后的分组。左右两侧用同一组边界下标，故 group 数恒相等、逐一配对
//（某侧某块输出为空时该组为空格、后续组仍对齐）；无 spans 时整段为一组。
// 服务端 spans 的偏移是 Unicode 码点计数（Python len），JS 字符串下标是 UTF-16 单元：
// 文本中每个星平面字符（emoji 等）在 JS 里占 2 个下标，直接当码点用会让分组边界
// 每遇到一个就提前 1 格（如把「雨季」从中间切开）。按该侧全文建码点→JS下标映射再换算。
function codePointToUtf16Map(text) {
  const map = [0];
  let u16 = 0;
  let cp = 0;
  for (const ch of String(text || "")) {
    u16 += ch.length;
    cp += 1;
    map[cp] = u16;
  }
  return map;
}

function chunkGroupRanges(spans, side, totalLen, text) {
  if (!spans || !spans.length) return [[0, totalLen || 0]];
  const cpMap = text != null ? codePointToUtf16Map(text) : null;
  const conv = (cp) => (cpMap && cp >= 0 && cp < cpMap.length ? cpMap[cp] : cp);
  const bounds = [];
  spans.forEach((span, i) => {
    if (span.k === "rewrite" && i < spans.length - 1) {
      bounds.push(conv(side === "in" ? span.i1 : span.o1));
    }
  });
  const ranges = [];
  let start = 0;
  for (const b of bounds) { ranges.push([start, b]); start = b; }
  const total = conv(side === "in" ? spans[spans.length - 1].i1 : spans[spans.length - 1].o1);
  ranges.push([start, total]);
  return ranges;
}

// 在指定列元素里建 chunk-group 并填入纯文本切片（text=null 时留空组）
function buildChunkGroups(colEl, ranges, text) {
  colEl.textContent = "";
  return ranges.map(([a, b]) => {
    const g = el("div", "chunk-group");
    if (text != null) g.textContent = String(text).slice(a, b);
    colEl.appendChild(g);
    return g;
  });
}

// 可见 diff 片段（带该侧可见字符坐标，供按 group 范围切片渲染）
function visibleSlices(segments, showDel, showIns) {
  const out = [];
  let pos = 0;
  for (const [op, text] of segments) {
    const vis = op === 0 || (op === -1 && showDel) || (op === 1 && showIns);
    if (!vis || !text) continue;
    out.push({ op, text, start: pos, end: pos + text.length });
    pos += text.length;
  }
  return out;
}

function fillChunkGroup(groupEl, slices, g0, g1) {
  groupEl.textContent = "";
  const frag = document.createDocumentFragment();
  for (const s of slices) {
    if (s.end <= g0 || s.start >= g1) continue;
    const sub = s.text.slice(Math.max(g0, s.start) - s.start, Math.min(g1, s.end) - s.start);
    if (!sub) continue;
    if (s.op === -1) frag.appendChild(el("span", "diff-del", sub));
    else if (s.op === 1) frag.appendChild(el("span", "diff-ins", sub));
    else frag.appendChild(document.createTextNode(sub));
  }
  groupEl.appendChild(frag);
}

// 分栏高亮按 chunk-group 渲染进统一栏：每组文本拼起来仍逐字等于该侧全文
function fillGroupsFromDiff(leftGroups, rightGroups, segments, leftRanges, rightRanges) {
  const ls = visibleSlices(segments, true, false);
  const rs = visibleSlices(segments, false, true);
  leftRanges.forEach((r, i) => { if (leftGroups[i]) fillChunkGroup(leftGroups[i], ls, r[0], r[1]); });
  rightRanges.forEach((r, i) => { if (rightGroups[i]) fillChunkGroup(rightGroups[i], rs, r[0], r[1]); });
}

// 统一双栏：合并表头（在滚动区内 sticky）+ 单滚动区 + 左右两列 chunk-group。
// 支持 subgrid 时两列按组对齐行高（见 .diff-grid .col）；不支持时降级为两列自然堆叠。
function makeUnifiedPane({ leftText = "", rightText = "", spans = null } = {}) {
  const pane = el("div", "pane unified-pane");
  const scrollEl = el("div", "pane-scroll");

  const head = el("div", "merged-head");
  const leftCell = el("div", "merged-head-cell");
  const leftCountEl = el("span", "pane-count", fmtCount((leftText || "").length));
  leftCell.append(el("span", "pane-title", "原文"), leftCountEl);
  const rightCell = el("div", "merged-head-cell");
  const rightCountEl = el("span", "pane-count", fmtCount((rightText || "").length));
  const expandBtn = el("button", "expand-btn", "展开"); // 整卡只有一个展开按钮（切换 .collapsed）
  expandBtn.type = "button";
  rightCell.append(el("span", "pane-title", "重写结果"), rightCountEl, expandBtn);
  head.append(leftCell, rightCell);

  const grid = el("div", "diff-grid");
  const colLeft = el("div", "col col-left");
  const colRight = el("div", "col col-right");
  grid.append(colLeft, colRight);
  scrollEl.append(head, grid);
  pane.appendChild(scrollEl);

  const leftRanges = chunkGroupRanges(spans, "in", (leftText || "").length, leftText || "");
  const rightRanges = chunkGroupRanges(spans, "out", (rightText || "").length, rightText || "");
  const leftGroups = buildChunkGroups(colLeft, leftRanges, leftText || "");
  const rightGroups = buildChunkGroups(colRight, rightRanges, rightText || "");
  grid.style.gridTemplateRows = `repeat(${Math.max(leftRanges.length, rightRanges.length)}, auto)`;

  return {
    pane, scrollEl, head, grid, colLeft, colRight,
    leftGroups, rightGroups, leftRanges, rightRanges,
    leftCountEl, rightCountEl, expandBtn,
  };
}

function wireExpand(card, btn) {
  btn.addEventListener("click", () => {
    const collapsed = card.classList.toggle("collapsed");
    card.querySelectorAll(".expand-btn").forEach((b) => { b.textContent = collapsed ? "展开" : "收起"; });
  });
}

function syncExpandLabels(card) {
  const collapsed = card.classList.contains("collapsed");
  card.querySelectorAll(".expand-btn").forEach((b) => { b.textContent = collapsed ? "展开" : "收起"; });
}

// 自动滚动到卡片时，以卡片上的模型信息栏（.turn-meta）对齐主界面（#cardFlow）顶部，
// 而不是卡片边框顶部（卡片上内边距会让信息栏离顶部有一截）。
// 最后一张卡贴顶时内容总高不够、浏览器会把 scrollTop 夹住：先在流尾临时放一个
// 空白 spacer 把可滚区域补足到目标位置（不能改 .card-flow 的 padding-bottom：
// 那会缩小容器内容盒，让收起卡的 100cqh 跟着缩短）；补足仅在本次贴顶有效，
// 用户手动滚动（滚轮/触摸）或切会话时收起，不常驻留白
// （切回该会话恢复 meta 贴顶位置时再补足，见 selectSession 的恢复分支）。
let metaAlignPadApplied = false;
let metaAlignSpacer = null;
function clearMetaAlignPad() {
  if (metaAlignSpacer) metaAlignSpacer.style.height = "0px";
  metaAlignPadApplied = false;
}
function applyMetaAlignPad(extraPx) {
  if (!metaAlignSpacer) {
    metaAlignSpacer = document.createElement("div");
    metaAlignSpacer.style.flex = "none";
    metaAlignSpacer.style.height = "0px";
    els.cardFlow.appendChild(metaAlignSpacer);
  }
  metaAlignSpacer.style.height = `${Math.max(0, extraPx)}px`;
  metaAlignPadApplied = true;
}
els.cardFlow.addEventListener("wheel", clearMetaAlignPad, { passive: true });
els.cardFlow.addEventListener("touchmove", clearMetaAlignPad, { passive: true });
function scrollCardMetaToTop(card) {
  if (!card) return;
  const meta = card.querySelector(".turn-meta") || card;
  clearMetaAlignPad(); // 回到自然布局再测量
  const flow = els.cardFlow;
  const flowRect = flow.getBoundingClientRect();
  const metaRect = meta.getBoundingClientRect();
  const desired = flow.scrollTop + (metaRect.top - flowRect.top);
  const deficit = desired - (flow.scrollHeight - flow.clientHeight);
  if (deficit > 0) applyMetaAlignPad(deficit + 2);
  meta.scrollIntoView({ behavior: "smooth", block: "start" });
}

// 卡片模型信息栏是否已在主界面（#cardFlow）可视区内（供进/出单栏对比决定要不要自动滚动：
// 新布局下单栏对比在原卡片位置内替换显示，已可见时无需跳动，不可见时才滚过去）
function isCardMetaVisible(card) {
  if (!card) return false;
  const meta = card.querySelector(".turn-meta") || card;
  const flowRect = els.cardFlow.getBoundingClientRect();
  const metaRect = meta.getBoundingClientRect();
  return metaRect.top >= flowRect.top && metaRect.top < flowRect.bottom;
}

function updateEmptyState() {
  const hasAny = els.completedCards.children.length > 0 || els.streamingCards.children.length > 0;
  els.emptyState.hidden = hasAny;
}

// 只重渲染已完成卡片；进行中的流式卡片由 activeJobs 维护，互不干扰
function renderTurns() {
  els.completedCards.innerHTML = "";
  for (const turn of currentTurns) els.completedCards.appendChild(renderTurnCard(turn));
  updateEmptyState();
}

// 按当前会话重新挂载仍在进行的流式卡片（切会话回来不丢）
function renderStreamingCards() {
  els.streamingCards.innerHTML = "";
  for (const job of activeJobs.values()) {
    if (job.sessionId === currentSessionId) els.streamingCards.appendChild(job.card);
  }
  updateEmptyState();
}

function updateJobStatus() {
  const n = activeJobs.size;
  if (!n) {
    els.streamStatus.textContent = "";
    return;
  }
  const latest = [...activeJobs.values()].pop();
  const progress = latest && latest.progress ? ` · ${latest.progress}` : "";
  els.streamStatus.textContent = n === 1
    ? `正在重写${progress}…`
    : `${n} 个任务正在重写${progress}…`;
}

function renderTurnCard(turn) {
  const card = el("article", "turn-card collapsed"); // 默认收起
  card.dataset.turnId = turn.id;

  const presetName = presetOfTurn(turn);
  const metaText =
    `${turn.model || ""} · 温度： ${escNum(turn.temp)} · Top_p： ${escNum(turn.top_p)}` +
    (presetName ? ` · 预设： ${presetName}` : "") +
    ` · ${fmtDateTime(turn.created_at)}` + fmtElapsed(turn.elapsed_ms);
  card.appendChild(el("div", "turn-meta", metaText));

  const uni = makeUnifiedPane({ leftText: turn.raw_input, rightText: turn.output, spans: turn.block_spans });
  wireExpand(card, uni.expandBtn);
  attachPaneContextMenu(uni.colLeft, uni.colLeft, () => turn.raw_input, "复制原文");
  attachPaneContextMenu(uni.colRight, uni.colRight, () => turn.output, "复制结果");
  const content = el("div", "turn-content", null);
  content.append(uni.pane);

  // Diff：左右分栏高亮常驻在「原文 / 重写结果」两栏内（生成结束后自动计算），
  // 「对比差异」按钮只在分栏与单栏混合之间切换。单栏容器默认隐藏。
  const diffWrap = el("div", "diff-wrap");
  diffWrap.hidden = true;
  const diffColumns = el("div", "diff-columns single");
  diffWrap.appendChild(diffColumns);

  card.append(content, diffWrap);

  let diffMode = "off"; // off=两栏分栏高亮（常驻） | "inline"=单栏混合对比
  let diffData = null; // {segments, added, deleted}
  const diffStatsEl = el("span", "diff-mini-stats", null);

  function updateDiffStats() {
    if (!diffData) return;
    diffStatsEl.innerHTML = "";
    diffStatsEl.append(
      el("span", "stat-add", `新增 ${diffData.added} 字`),
      document.createTextNode(" · "),
      el("span", "stat-del", `删减 ${diffData.deleted} 字`),
    );
  }

  // 分栏高亮按 chunk-group 渲染进统一栏的两列（组间不另插入分隔元素，边框即分隔）
  function renderSplitDiff() {
    if (!diffData) return;
    fillGroupsFromDiff(uni.leftGroups, uni.rightGroups, diffData.segments, uni.leftRanges, uni.rightRanges);
  }

  function renderInlineDiff() {
    if (!diffData) return;
    diffColumns.innerHTML = "";
    const p = makeDiffPane("对比", diffData.segments, true, true);
    attachPaneContextMenu(p.pane, p.body, () => p.body.innerText, "复制可见文本");
    diffColumns.appendChild(p.pane);
    diffColumns.querySelectorAll(".expand-btn").forEach((b) => wireExpand(card, b));
    syncExpandLabels(card);
  }

  async function ensureDiff() {
    if (diffData) return diffData;
    diffData = await computeDiffCached(turn);
    updateDiffStats();
    renderSplitDiff();
    if (diffMode === "inline") renderInlineDiff();
    return diffData;
  }
  // 生成结束（本卡由 loadTurns 渲染）/历史卡片挂载后自动计算；失败就保持纯文本两栏，不打扰
  ensureDiff().catch(() => {});

  async function toggleDiff() {
    if (diffMode === "inline") {
      diffMode = "off";
      diffWrap.hidden = true;
      content.hidden = false;
      diffBtn.textContent = "对比差异";
      // 退出单栏回到原卡片位置：信息栏不可见时才滚到顶部（展开态），已可见则原地不动
      if (!isCardMetaVisible(card)) scrollCardMetaToTop(card);
      return;
    }
    try {
      await ensureDiff();
    } catch (err) {
      toast(`差异计算失败：${err.message}`);
      return;
    }
    diffMode = "inline";
    diffWrap.hidden = false;
    content.hidden = true;
    diffBtn.textContent = "退出对比";
    renderInlineDiff();
    // 单栏对比在原卡片位置内显示：信息栏不可见时才滚到顶部，已可见则不跳动
    if (!isCardMetaVisible(card)) scrollCardMetaToTop(card);
  }

  const actions = el("div", "turn-actions");
  const diffBtn = actionButton("对比差异", toggleDiff);
  actions.append(
    actionButton("⧉ 复制原文", () => copyText(turn.raw_input, "已复制原文")),
    actionButton("⧉ 复制结果", () => copyText(turn.output, "已复制重写结果")),
    actionButton("↻ 重新生成", () => regenerateTurn(turn)),
    diffBtn,
    actionButton("✦ 继续润色", () => {
      els.inputBox.value = turn.output;
      autoGrowInput();
      els.inputBox.focus();
      els.composer.scrollIntoView({ behavior: "smooth", block: "end" });
      toast("已将重写结果填入输入框，可继续润色");
    }),
    actionButton("🗑 删除", async () => {
      if (!confirm("确定删除该轮重写记录？log.jsonl 中的历史语料不会被删除。")) return;
      try {
        await api(`/api/turns/${turn.id}`, { method: "DELETE" });
        await loadTurns();
        await refreshSessions();
        syncHeader();
      } catch (err) { toast(`删除失败：${err.message}`); }
    }, true),
    diffStatsEl, // 增删统计紧跟在「删除」右边（见 .diff-mini-stats）
  );
  card.appendChild(actions);
  return card;
}

function makeDiffPane(title, segments, showDel, showIns, getAllText = null, copyAllLabel = null) {
  const pane = el("div", "pane");
  const head = el("div", "pane-head");
  head.appendChild(el("span", "pane-title", title));
  const expandBtn = el("button", "expand-btn", "展开"); // 与卡片默认收起一致
  expandBtn.type = "button";
  head.appendChild(expandBtn);
  const body = el("div", "diff-body");
  const frag = document.createDocumentFragment();
  for (const [op, text] of segments) {
    if (op === 0) frag.appendChild(document.createTextNode(text));
    else if (op === -1 && showDel) {
      const s = el("span", "diff-del", text);
      frag.appendChild(s);
    } else if (op === 1 && showIns) {
      const s = el("span", "diff-ins", text);
      frag.appendChild(s);
    }
  }
  body.appendChild(frag);
  pane.append(head, body);
  if (copyAllLabel && getAllText) attachPaneContextMenu(pane, body, getAllText, copyAllLabel);
  return { pane, body };
}

/* ---------------- Diff Web Worker ---------------- */

let diffWorker = null;
let diffSeq = 0;
const diffPending = new Map();

function computeDiff(oldText, newText) {
  if (!diffWorker) {
    diffWorker = new Worker("diff-worker.js");
    diffWorker.onmessage = (e) => {
      const { id, segments, added, deleted, error } = e.data || {};
      const pending = diffPending.get(id);
      if (!pending) return;
      diffPending.delete(id);
      if (error) pending.reject(new Error(error));
      else pending.resolve({ segments, added, deleted });
    };
    diffWorker.onerror = (e) => {
      for (const p of diffPending.values()) p.reject(new Error(e.message || "Worker 错误"));
      diffPending.clear();
      diffWorker = null;
    };
  }
  const id = ++diffSeq;
  return new Promise((resolve, reject) => {
    diffPending.set(id, { resolve, reject });
    diffWorker.postMessage({ id, oldText, newText });
  });
}

// 按轮次缓存 diff 结果（Promise 去重）：分栏高亮常驻后卡片重挂载（切会话回来）不重算
const diffCache = new Map();
function computeDiffCached(turn) {
  if (!turn || !turn.id) return computeDiff(turn.raw_input, turn.output);
  let p = diffCache.get(turn.id);
  if (!p) {
    p = computeDiff(turn.raw_input, turn.output);
    diffCache.set(turn.id, p);
    p.catch(() => diffCache.delete(turn.id));
  }
  return p;
}

/* ---------------- 流式重写 ---------------- */

async function loadTurns() {
  if (!currentSessionId) { currentTurns = []; renderTurns(); return; }
  const data = await api(`/api/sessions/${currentSessionId}/turns`);
  currentTurns = data.turns || [];
  renderTurns();
}

// 停止某个进行中的任务（流式卡片上的按钮）：先通知后端停止上游，再中断本地连接兜底
function stopJob(key) {
  const job = activeJobs.get(key);
  if (!job) return;
  job.stopRequested = true;
  if (job.stopBtn) {
    job.stopBtn.disabled = true;
    job.stopBtn.textContent = "停止中…";
  }
  if (job.jobId) {
    fetch(`/api/jobs/${job.jobId}/stop`, { method: "POST", keepalive: true }).catch(() => {});
  }
  if (job.abortCtrl) job.abortCtrl.abort();
}

function findSelectionForModel(model) {
  for (const p of config.providers || []) {
    if ((p.models || []).includes(model)) return { providerId: p.id, model };
  }
  return null;
}

function regenerateTurn(turn) {
  const selection = findSelectionForModel(turn.model);
  if (!selection) {
    toast(`该轮模型「${turn.model}」已不在模型设置中，请先添加该模型或改用当前模型重写。`);
    return;
  }
  const preset = (config.presets || []).find((p) => p.prompt === turn.prompt)
    || { name: presetOfTurn(turn) || "预设", prompt: turn.prompt || "" };
  startRewrite({
    text: turn.raw_input,
    selection,
    temp: turn.temp,
    topP: turn.top_p,
    preset,
    fromComposer: false,
  });
}

async function startRewrite(opts = {}) {
  const text = opts.text != null ? opts.text : els.inputBox.value;
  if (!text || !text.trim()) { toast("请先粘贴或输入需要重写的原文。"); els.inputBox.focus(); return; }

  const selection = opts.selection || parseModelValue(els.modelSelect.value);
  if (!selection || !selection.model) {
    toast("未选择模型：请先打开「模型设置」添加服务与模型列表。");
    return;
  }
  const preset = opts.preset || selectedPreset();
  const temp = opts.temp != null ? Number(opts.temp) : parseFloat(els.tempSelect.value);
  const topP = opts.topP != null ? Number(opts.topP) : parseFloat(els.topPSelect.value);
  const fromComposer = opts.fromComposer !== false && opts.text == null;

  if (!currentSessionId) await createAndSelectSession();

  // 并发任务：每张流式卡片独立，提交后立即释放输入框，可继续发送下一卡
  const jobKey = ++jobSeq;
  const job = {
    key: jobKey,
    sessionId: currentSessionId,
    abortCtrl: new AbortController(),
    jobId: null,
    stopRequested: false,
    progress: "",
    card: null,
    statusEl: null,
    stopBtn: null,
  };
  activeJobs.set(jobKey, job);

  const tempCard = renderStreamingCard(text, selection.model, temp, topP, preset.name, () => stopJob(jobKey));
  job.card = tempCard.card;
  job.statusEl = tempCard.status;
  job.stopBtn = tempCard.stopBtn;
  renderStreamingCards();
  tempCard.card.scrollIntoView({ behavior: "smooth", block: "end" });
  if (fromComposer) {
    els.inputBox.value = "";
    autoGrowInput();
  }
  updateJobStatus();

  let pending = "";
  let totalOutLen = 0;
  let streamBlocks = [];
  function appendOut(text) {
    tempCard.outNode.appendData(text);
    totalOutLen += text.length;
    tempCard.outCount.textContent = fmtCount(totalOutLen);
    // 收起状态下统一滚动区限高滚动：流式期间跟随输出光标（而非滚到最底部——
    // 左栏长文本在底部时右栏当前输出可能在可视区上方看不见），保证新输出可见
    if (tempCard.card.classList.contains("collapsed") && tempCard.ensureCursorVisible) {
      tempCard.ensureCursorVisible();
    }
  }
  // 重写块结束（非末块）时进入下一个 chunk-group 输出
  function advanceChunkGroup() {
    if (tempCard.advanceGroup) tempCard.advanceGroup();
    if (tempCard.card.classList.contains("collapsed") && tempCard.ensureCursorVisible) {
      tempCard.ensureCursorVisible();
    }
  }
  const flushTimer = setInterval(() => {
    if (pending) {
      const text = pending;
      pending = ""; // 先清再追加：追加中抛错也不会反复追加同一段
      appendOut(text);
      maybeScrollBottom();
    }
  }, 100);
  function flushNow() {
    if (pending) { const text = pending; pending = ""; appendOut(text); }
  }
  function maybeScrollBottom() {
    const flow = els.cardFlow;
    if (flow.scrollHeight - flow.scrollTop - flow.clientHeight < 220) {
      flow.scrollTop = flow.scrollHeight;
    }
  }

  let doneData = null;
  let streamError = null;
  try {
    const resp = await fetch("/api/rewrite", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: job.sessionId,
        text,
        model: selection.model,
        provider_id: selection.providerId,
        temp,
        top_p: topP,
        preset_name: preset.name || "",
        prompt: preset.prompt || "",
      }),
      signal: job.abortCtrl.signal,
    });
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(data.error || `重写请求失败（HTTP ${resp.status}）`);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    let streamFinished = false;
    for (;;) {
      if (streamFinished) break;
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let sep;
      while ((sep = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, sep);
        buf = buf.slice(sep + 2);
        const parsed = parseSseBlock(block);
        if (!parsed) continue;
        const { event, data } = parsed;
        if (event === "meta") {
          job.jobId = data.job_id;
          job.progress = `共 ${data.total_blocks} 块`;
          tempCard.status.textContent = ` · 生成中（共 ${data.total_blocks} 块）`;
          updateJobStatus();
          streamBlocks = Array.isArray(data.blocks) ? data.blocks : [];
          if (streamBlocks.length) {
            let off = 0;
            const inSpans = streamBlocks.map((b) => {
              const span = { k: b.kind, i0: off, i1: off + (b.chars || 0) };
              off += b.chars || 0;
              return span;
            });
            if (tempCard.applyMetaSpans) tempCard.applyMetaSpans(inSpans);
          }
        } else if (event === "block_start") {
          if (data.kind === "rewrite") {
            job.progress = `第 ${data.index + 1}/${data.total} 块`;
            tempCard.status.textContent = ` · 生成中（第 ${data.index + 1}/${data.total} 块）`;
            updateJobStatus();
          }
        } else if (event === "delta") {
          pending += data.text || "";
        } else if (event === "block_done") {
          flushNow();
          const blk = streamBlocks[data.index];
          if (blk && blk.kind === "rewrite" && data.index < streamBlocks.length - 1) {
            advanceChunkGroup();
          }
        } else if (event === "done") {
          doneData = data;
          streamFinished = true;
        } else if (event === "error") {
          throw new Error(data.message || "生成失败");
        } else if (event === "aborted") {
          throw Object.assign(new Error("生成已停止"), { __aborted: true });
        }
      }
    }
    flushNow();
    if (!doneData) throw new Error("连接中断，未收到完整的生成结果。");
  } catch (err) {
    streamError = err;
  } finally {
    clearInterval(flushTimer);
    flushNow();
  }

  const wasStopped = job.stopRequested || (streamError && (streamError.__aborted || streamError.name === "AbortError"));
  activeJobs.delete(jobKey);
  renderStreamingCards();
  updateJobStatus();

  if (streamError || !doneData) {
    tempCard.card.remove();
    if (wasStopped) toast("已停止生成，未保存该轮记录。");
    else toast(`重写失败：${streamError ? streamError.message : "未知错误"}`);
    return;
  }

  // 成功：临时卡片已摘除，刷新该会话的已完成卡片（不影响其它仍在进行的流式卡片）
  const doneSessionId = doneData.session_id || job.sessionId;
  await refreshSessions().catch(() => {});
  if (doneSessionId === currentSessionId) {
    await loadTurns().catch(() => {});
    syncHeader();
  }
}

function renderStreamingCard(rawText, model, temp, topP, presetName, onStop = null) {
  const card = el("article", "turn-card streaming collapsed"); // 默认收起，流式时结果栏自动贴底
  const meta = el("div", "turn-meta");
  meta.textContent = `${model} · 温度： ${escNum(temp)} · Top_p： ${escNum(topP)}` +
    (presetName ? ` · 预设： ${presetName}` : "");
  const status = el("span", "gen-status", " · 生成中…");
  meta.appendChild(status);

  const uni = makeUnifiedPane({ leftText: rawText, rightText: "", spans: null });
  wireExpand(card, uni.expandBtn);
  attachPaneContextMenu(uni.colLeft, uni.colLeft, () => rawText, "复制原文");
  attachPaneContextMenu(uni.colRight, uni.colRight, () => uni.colRight.textContent, "复制结果");
  const content = el("div", "turn-content");
  content.append(uni.pane);
  const actions = el("div", "turn-actions");
  const stopBtn = actionButton("■ 停止生成", () => { if (onStop) onStop(); }, true);
  actions.appendChild(stopBtn);
  card.append(meta, content, actions);

  // 流式输出按 chunk-group 追加：初始只有一组，收到 meta 后按块边界预建全部组
  let curGroupIdx = 0;
  const api = {
    card, status, stopBtn,
    scrollEl: uni.scrollEl,
    outCount: uni.rightCountEl,
    outNode: null,
    applyMetaSpans(inSpans) {
      const carried = api.outNode ? api.outNode.textContent : "";
      const lRanges = chunkGroupRanges(inSpans, "in", rawText.length, rawText);
      uni.leftRanges = lRanges;
      uni.leftGroups = buildChunkGroups(uni.colLeft, lRanges, rawText);
      uni.rightGroups = buildChunkGroups(uni.colRight, lRanges.map(() => [0, 0]), null);
      uni.grid.style.gridTemplateRows = `repeat(${lRanges.length}, auto)`;
      curGroupIdx = 0;
      const node = document.createTextNode(carried);
      uni.rightGroups[0].appendChild(node);
      uni.rightGroups[0].classList.add("stream-cursor");
      api.outNode = node;
    },
    // 统一滚动区内保证输出光标（当前文本节点末尾）可见：超出下沿时下滚贴齐，
    // 回到吸顶表头之下时上滚；只动本卡滚动区，不带动外层 cardFlow
    ensureCursorVisible() {
      if (!api.outNode) return;
      try {
        const scroller = uni.scrollEl;
        const range = document.createRange();
        range.selectNodeContents(api.outNode);
        range.collapse(false);
        const r = range.getBoundingClientRect();
        const sr = scroller.getBoundingClientRect();
        const headH = (uni.head && uni.head.offsetHeight) || 0;
        if (r.bottom > sr.bottom - 8) scroller.scrollTop += r.bottom - (sr.bottom - 8);
        else if (r.top < sr.top + headH) scroller.scrollTop -= (sr.top + headH - r.top);
      } catch { /* 跟随失败只影响观感，不得中断流式（否则定时器会反复追加同一段） */ }
    },
    advanceGroup() {
      // meta 未到或组数不足时补建一组（左右同步加行，保持配对）
      if (curGroupIdx >= uni.rightGroups.length - 1) {
        const gr = el("div", "chunk-group");
        const gl = el("div", "chunk-group");
        uni.colRight.appendChild(gr);
        uni.colLeft.appendChild(gl);
        uni.rightGroups.push(gr);
        uni.leftGroups.push(gl);
        uni.grid.style.gridTemplateRows = `repeat(${uni.rightGroups.length}, auto)`;
      }
      uni.rightGroups[curGroupIdx].classList.remove("stream-cursor");
      curGroupIdx += 1;
      const node = document.createTextNode("");
      uni.rightGroups[curGroupIdx].appendChild(node);
      uni.rightGroups[curGroupIdx].classList.add("stream-cursor");
      api.outNode = node;
    },
  };
  const initNode = document.createTextNode("");
  uni.rightGroups[0].appendChild(initNode);
  uni.rightGroups[0].classList.add("stream-cursor");
  api.outNode = initNode;
  return api;
}

function parseSseBlock(block) {
  let event = "message";
  let dataStr = "";
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
  }
  if (!dataStr) return null;
  try {
    return { event, data: JSON.parse(dataStr) };
  } catch {
    return null;
  }
}

// （停止改为每张流式卡片独立按钮，见 stopJob）

/* ---------------- 视图切换 ---------------- */

function showSettingsView() {
  els.rewriteView.hidden = true;
  els.settingsView.hidden = false;
  els.settingsBtn.classList.add("active");
  els.tocBtn.hidden = true;
  closeToc();
  applyWindowTitle(SETTINGS_WINDOW_TITLE);
}

function showRewriteView() {
  els.settingsView.hidden = true;
  els.rewriteView.hidden = false;
  els.settingsBtn.classList.remove("active");
  els.tocBtn.hidden = false;
  syncHeader();
}

/* ---------------- 会话目录（悬浮面板） ---------------- */

function tocEntries() {
  const entries = [];
  for (const turn of currentTurns) {
    entries.push({
      text: turn.raw_input || "",
      streaming: false,
      target: els.completedCards.querySelector(`[data-turn-id="${turn.id}"]`),
    });
  }
  for (const job of activeJobs.values()) {
    if (job.sessionId !== currentSessionId || !job.card) continue;
    const firstBody = job.card.querySelector(".col-left");
    entries.push({ text: firstBody ? firstBody.textContent : "", streaming: true, target: job.card });
  }
  return entries;
}

function renderToc() {
  const list = els.tocList;
  list.innerHTML = "";
  const entries = tocEntries();
  if (!entries.length) {
    list.appendChild(el("div", "toc-empty", "暂无记录"));
    return;
  }
  for (const entry of entries) {
    const btn = el("button", "toc-item");
    btn.type = "button";
    const preview = String(entry.text || "").split("\n").slice(0, 2).join("\n");
    btn.appendChild(el("span", "toc-item-text", preview || "（空）"));
    if (entry.streaming) btn.appendChild(el("span", "toc-item-tag", "生成中"));
    btn.title = "跳转到该卡片";
    btn.addEventListener("click", () => {
      closeToc();
      const target = entry.target;
      if (!target) return;
      scrollCardMetaToTop(target);
      target.classList.remove("toc-flash");
      void target.offsetWidth; // 重启动画
      target.classList.add("toc-flash");
    });
    list.appendChild(btn);
  }
}

function openToc() {
  renderToc();
  els.tocPanel.hidden = false;
}

function closeToc() {
  if (els.tocPanel) els.tocPanel.hidden = true;
}

function escapeHtmlText(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

// 导出 HTML：每卡仅一张「原文（字数）| 重写结果（字数）」双列表格（纯静态、无脚本）
function buildSessionHtml() {
  const sess = sessions.find((s) => s.id === currentSessionId);
  const title = sess ? (sess.title || "seekie-rewrite") : "seekie-rewrite";
  const tables = currentTurns.map((turn) => {
    const raw = turn.raw_input || "";
    const out = turn.output || "";
    return `<table><thead><tr><th>原文 ${fmtCount(raw.length)}</th><th>重写结果 ${fmtCount(out.length)}</th></tr></thead>` +
      `<tbody><tr><td>${escapeHtmlText(raw)}</td><td>${escapeHtmlText(out)}</td></tr></tbody></table>`;
  }).join("\n");
  return `<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n<title>${escapeHtmlText(title)}</title>\n<style>\nbody { font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif; margin: 24px; color: #26300f; }\ntable { border-collapse: collapse; width: 100%; margin: 0 0 24px; }\nth, td { border: 1px solid #dde8c3; padding: 10px 12px; text-align: left; vertical-align: top; width: 50%; font-size: 14px; line-height: 1.7; white-space: pre-wrap; word-break: break-word; }\nth { background: #f0f9dc; }\n</style>\n</head>\n<body>\n${tables}\n</body>\n</html>`;
}

function exportSessionHtml() {
  if (!currentTurns.length) { toast("暂无可导出的记录。"); return; }
  const sess = sessions.find((s) => s.id === currentSessionId);
  const base = ((sess && sess.title) || "seekie-rewrite").replace(/[\\/:*?"<>|]/g, "_").trim() || "seekie-rewrite";
  // Blob 下载：桌面端由 pywebview 内置下载处理弹保存框（启动时已开 ALLOW_DOWNLOADS），浏览器里为普通下载
  const blob = new Blob([buildSessionHtml()], { type: "text/html;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${base}.html`;
  document.body.appendChild(a);
  a.addEventListener("click", (e) => e.stopPropagation()); // 防止冒泡触发目录面板的外部点击关闭
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  toast("已导出 HTML。");
}

els.tocBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  if (els.tocPanel.hidden) openToc(); else closeToc();
});
els.tocExportBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  exportSessionHtml();
});
els.tocPanel.addEventListener("click", (e) => e.stopPropagation());
document.addEventListener("click", (e) => {
  if (!els.tocPanel.hidden && !e.target.closest("#tocPanel, #tocBtn")) closeToc();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeToc();
});

/* ---------------- 模型设置页 ---------------- */

function selectedProvider() {
  return (config.providers || []).find((p) => p.id === settingsProviderId)
    || (config.providers || [])[0]
    || null;
}

function renderProviders() {
  els.providerList.innerHTML = "";
  for (const p of config.providers || []) {
    const item = el("div", "provider-item" + (p.id === settingsProviderId ? " active" : ""));
    const name = el("div", "p-name", p.name || "未命名服务");
    const base = el("div", "p-base", p.api_base || "（未填写 api_base）");
    const del = el("button", "p-del", "✕");
    del.type = "button";
    del.title = "删除服务";
    del.addEventListener("click", async (e) => {
      e.stopPropagation();
      if ((config.providers || []).length <= 1) { toast("至少保留一个服务。"); return; }
      if (!confirm(`确定删除服务「${p.name}」？`)) return;
      config.providers = config.providers.filter((x) => x.id !== p.id);
      if (settingsProviderId === p.id) settingsProviderId = config.providers[0].id;
      try {
        await persistConfigNow();
        renderProviders();
        renderProviderForm();
      } catch (err) { toast(`删除服务失败：${err.message}`); }
    });
    item.append(name, base, del);
    item.addEventListener("click", () => {
      settingsProviderId = p.id;
      renderProviders();
      renderProviderForm();
    });
    els.providerList.appendChild(item);
  }
}

function renderProviderForm() {
  const p = selectedProvider();
  if (!p) return;
  settingsProviderId = p.id;
  els.providerName.value = p.name || "";
  els.providerBase.value = p.api_base || "";
  els.providerKey.value = p.api_key || "";
  els.providerKey.type = "password";
  els.providerModels.value = (p.models || []).join("\n");
}

function bindProviderField(input, apply) {
  input.addEventListener("input", () => {
    const p = selectedProvider();
    if (!p) return;
    apply(p, input.value);
    renderProviders();
    persistConfigDebounced();
  });
}

function renderPresetEditor() {
  els.presetList.innerHTML = "";
  (config.presets || []).forEach((preset, idx) => {
    const row = el("div", "preset-row");
    const head = el("div", "preset-row-head");
    const nameInput = el("input");
    nameInput.type = "text";
    nameInput.value = preset.name || "";
    nameInput.placeholder = "预设名称";
    const delBtn = el("button", "preset-del", "删除");
    delBtn.type = "button";
    delBtn.addEventListener("click", async () => {
      if ((config.presets || []).length <= 1) { toast("至少保留一个预设。"); return; }
      if (!confirm(`确定删除预设「${preset.name}」？`)) return;
      config.presets.splice(idx, 1);
      try {
        await persistConfigNow();
        renderPresetEditor();
      } catch (err) { toast(`删除预设失败：${err.message}`); }
    });
    head.append(nameInput, delBtn);
    const promptInput = el("textarea");
    promptInput.rows = 3;
    promptInput.value = preset.prompt || "";
    promptInput.placeholder = "该预设的提示词（将以「提示词 + 换行 + 待重写块」形式发送）";
    nameInput.addEventListener("input", () => { preset.name = nameInput.value; persistConfigDebounced(); });
    promptInput.addEventListener("input", () => { preset.prompt = promptInput.value; persistConfigDebounced(); });
    row.append(head, promptInput);
    els.presetList.appendChild(row);
  });
}

async function openSettings() {
  settingsProviderId = config.selected_provider_id || (config.providers[0] && config.providers[0].id);
  renderProviders();
  renderProviderForm();
  renderPresetEditor();
  els.savedTip.textContent = "";
  showSettingsView();
}

/* ---------------- 预设编辑浮层 ---------------- */

let editingPresetIndex = 0;

function openPresetModal() {
  editingPresetIndex = Number(els.presetSelect.value || 0);
  const p = selectedPreset();
  els.presetEditName.value = p.name || "";
  els.presetEditPrompt.value = p.prompt || "";
  els.presetModal.hidden = false;
  els.presetEditName.focus();
}

async function savePresetModal() {
  const name = els.presetEditName.value.trim();
  if (!name) { toast("预设名称不能为空。"); return; }
  config.presets[editingPresetIndex] = { name, prompt: els.presetEditPrompt.value };
  try {
    await persistConfigNow();
    els.presetSelect.selectedIndex = editingPresetIndex;
    els.presetModal.hidden = true;
    if (!els.settingsView.hidden) renderPresetEditor();
    toast("预设已保存");
  } catch (err) { toast(`保存预设失败：${err.message}`); }
}

/* ---------------- 事件绑定 ---------------- */

els.newSessionBtn.addEventListener("click", async () => {
  try {
    await createAndSelectSession();
  } catch (err) { toast(`新建会话失败：${err.message}`); }
});

els.settingsBtn.addEventListener("click", () => { openSettings().catch((e) => toast(e.message)); });
els.backBtn.addEventListener("click", () => {
  showRewriteView();
  rebuildModelSelect();
  rebuildPresetSelect();
  syncHeader();
});

els.rewriteBtn.addEventListener("click", () => {
  // 主按钮始终是「重写」：每次点击都以当前输入开启一张新卡片；
  // 停止某个进行中的任务请点该流式卡片上的「停止生成」。
  startRewrite();
});

els.inputBox.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    startRewrite();
  }
});

// 输入框高度自适应内容（上限见 CSS max-height 38vh）
els.inputBox.addEventListener("input", autoGrowInput);
window.addEventListener("resize", autoGrowInput);
document.addEventListener("scroll", closeContextMenu, true);

// 输入框右键菜单：剪切 / 复制 / 粘贴 / 全选 / 清空
els.inputBox.addEventListener("contextmenu", (e) => {
  e.preventDefault();
  const ta = els.inputBox;
  const editable = !ta.disabled;
  const hasSel = ta.selectionStart != null && ta.selectionStart !== ta.selectionEnd;
  const selectedText = hasSel ? ta.value.slice(ta.selectionStart, ta.selectionEnd) : "";
  showContextMenu(e.clientX, e.clientY, [
    {
      label: "剪切",
      disabled: !editable || !hasSel,
      onClick: async () => {
        const ok = await copyText(selectedText);
        if (!ok) return; // 复制失败不删原文，避免丢字
        ta.focus();
        ta.setRangeText("", ta.selectionStart, ta.selectionEnd, "end");
        ta.dispatchEvent(new Event("input", { bubbles: true }));
      },
    },
    {
      label: "复制",
      disabled: !hasSel,
      onClick: () => copyText(selectedText, "已复制"),
    },
    {
      label: "粘贴",
      disabled: !editable,
      onClick: async () => {
        ta.focus();
        const res = await readClipboardText();
        if (res.ok) {
          if (res.text) {
            ta.setRangeText(res.text, ta.selectionStart, ta.selectionEnd, "end");
            ta.dispatchEvent(new Event("input", { bubbles: true }));
          }
        } else if (!document.execCommand("paste")) {
          toast("无法读取系统剪贴板，请按 Ctrl+V 粘贴。");
        }
      },
    },
    "separator",
    {
      label: "全选",
      disabled: !ta.value,
      onClick: () => { ta.focus(); ta.select(); },
    },
    {
      label: "清空输入",
      disabled: !editable || !ta.value,
      onClick: () => {
        ta.value = "";
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        ta.focus();
      },
    },
  ]);
});

// Ctrl+Shift+I（及 F12）打开/关闭开发者工具：仅在桌面窗口（pywebview 桥接存在）时拦截，
// 普通浏览器中不拦截，保持浏览器原生行为。
document.addEventListener("keydown", (e) => {
  const isI = e.key && e.key.toLowerCase() === "i";
  if (!((e.ctrlKey && e.shiftKey && isI) || e.key === "F12")) return;
  const apiObj = window.pywebview && window.pywebview.api;
  if (!apiObj || typeof apiObj.toggle_devtools !== "function") return;
  e.preventDefault();
  Promise.resolve(apiObj.toggle_devtools())
    .then((r) => {
      if (r && r.ok === false) toast(`开发者工具操作失败：${r.error || "未知错误"}`);
    })
    .catch((err) => toast(`开发者工具操作失败：${err && err.message ? err.message : err}`));
});

els.modelSelect.addEventListener("change", () => {
  const sel = parseModelValue(els.modelSelect.value);
  if (!sel) return;
  config.selected_provider_id = sel.providerId;
  config.selected_model = sel.model;
  persistConfigDebounced();
});

els.tempSelect.addEventListener("change", () => {
  config.default_temp = parseFloat(els.tempSelect.value);
  persistConfigDebounced();
});
els.topPSelect.addEventListener("change", () => {
  config.default_top_p = parseFloat(els.topPSelect.value);
  persistConfigDebounced();
});
els.presetSelect.addEventListener("change", () => {
  if (currentSessionId) {
    api(`/api/sessions/${currentSessionId}`, {
      method: "PATCH",
      body: JSON.stringify({ preset_name: selectedPreset().name }),
    }).then(() => refreshSessions()).catch(() => {});
  }
});

els.editPresetBtn.addEventListener("click", openPresetModal);
els.presetSaveBtn.addEventListener("click", savePresetModal);
els.presetCancelBtn.addEventListener("click", () => { els.presetModal.hidden = true; });
els.presetModal.addEventListener("click", (e) => {
  if (e.target === els.presetModal) els.presetModal.hidden = true;
});

els.addProviderBtn.addEventListener("click", async () => {
  const p = {
    id: genId("provider"),
    name: "新服务",
    api_base: "http://127.0.0.1:11434/v1",
    api_key: "",
    models: [],
  };
  config.providers.push(p);
  settingsProviderId = p.id;
  try {
    await persistConfigNow();
    renderProviders();
    renderProviderForm();
    els.providerName.focus();
    els.providerName.select();
  } catch (err) { toast(`添加服务失败：${err.message}`); }
});

els.toggleKeyBtn.addEventListener("click", () => {
  els.providerKey.type = els.providerKey.type === "password" ? "text" : "password";
});

bindProviderField(els.providerName, (p, v) => { p.name = v; });
bindProviderField(els.providerBase, (p, v) => { p.api_base = v; });
bindProviderField(els.providerKey, (p, v) => { p.api_key = v; });
bindProviderField(els.providerModels, (p, v) => {
  p.models = v.split("\n").map((s) => s.trim()).filter(Boolean);
});

els.addPresetBtn.addEventListener("click", async () => {
  config.presets.push({ name: "新预设", prompt: "" });
  try {
    await persistConfigNow();
    renderPresetEditor();
  } catch (err) { toast(`添加预设失败：${err.message}`); }
});

/* ---------------- 初始化 ---------------- */

(async function init() {
  try {
    config = await api("/api/config");
  } catch (e) {
    toast(`加载配置失败：${e.message}`);
    config = { providers: [], presets: [], window: {} };
  }
  buildParamSelects();
  rebuildModelSelect();
  rebuildPresetSelect();

  try {
    await refreshSessions();
    if (sessions.length) {
      await selectSession(sessions[0].id);
    } else {
      await createAndSelectSession();
    }
  } catch (e) {
    toast(`加载会话失败：${e.message}`);
  }
  autoGrowInput();
  els.inputBox.focus();
})();
