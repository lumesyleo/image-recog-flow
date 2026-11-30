/* Velluwork — 通用工作台前端
 *
 * 这一层不认识任何业务。它只做三件事：
 *   1. 按 /api/state 返回的 view 画面板（七种块：checks / list / form / progress / results / notice / html）
 *   2. 把用户操作换成 POST /api/run {kind, id, params}
 *   3. 按游标拉日志、按版本号增量重绘
 *
 * 布局：左侧纵向导航 + 右侧内容区。
 *   导航项（page）由宿主定义，面板用 page= 挂到某一页下；page="*" 的横幅横跨所有页。
 *   每一页在 DOM 里都有一块自己的 .pane，切换只是显示/隐藏——不摘 DOM，
 *   摘了用户在别的页填了一半的内容就没了，跨页取值（开始按钮要读别的页的表单）也会读不到。
 *
 * 之所以不引入框架：这些加起来不到 700 行，而一个构建链会把这个"拖进项目就能跑"
 * 的东西变成"先装 node_modules 再跑"。面板按 JSON 指纹比对，没变就不动 DOM。
 */

const POLL_BUSY = 320;
const POLL_IDLE = 1200;
const CUSTOM = "__custom__";

const S = {
  v: null,
  logSeq: 0,
  cSeq: 0,
  view: null,
  timers: new Set(),
  busy: false,
  booted: false,
  // 当前导航项。导航既是工作流的入口，也是「设置」这类低频内容的容器。
  // 记在 localStorage，刷新后还在原来那页。
  page: null,
  pages: [],
  conn: { down: false, since: 0, fails: 0 },
};

const panelState = new Map();  // 面板 id -> { hash, fields: {key: {...}}, root }
const panes = new Map();       // 导航项 id -> { root, bar, top, rail, main, bottom, cols }
let logEl = null;
let bootEl;
let contentEl, navEl, topEl, sideEl, scrimEl, footEl;

/* ------------------------------------------------------------------ 工具 */

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
));

const pct = (v) => `${Math.round(Math.max(0, Math.min(1, Number(v) || 0)) * 100)}%`;

function el(tag, cls, html) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html != null) n.innerHTML = html;
  return n;
}

function icon(name) {
  const i = el("i", `bi ${name || "bi-dot"}`);
  return i;
}

function iconHtml(name, extra = "") {
  return `<i class="bi ${esc(name || "bi-dot")} ${extra}"></i>`;
}

async function post(path, body) {
  const r = await fetch(path, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  let data = {};
  try { data = await r.json(); } catch { /* 服务端 500 时可能没有 JSON */ }
  if (!r.ok && !data.error) data.error = `服务端返回 ${r.status}`;
  return data;
}

/* ------------------------------------------------------------------ 提示 */

function toast(t) {
  const text = typeof t === "string" ? t : t.text;
  const tone = (typeof t === "object" && t.tone) || "info";
  const ic = { ok: "bi-check-circle-fill", fail: "bi-x-circle-fill", warn: "bi-exclamation-triangle-fill" }[tone] || "bi-info-circle-fill";
  const box = el("div", `toast ${tone}`, `${iconHtml(ic)}<div>${esc(text)}</div>`);
  document.getElementById("toasts").appendChild(box);
  setTimeout(() => {
    box.style.transition = "opacity .2s";
    box.style.opacity = "0";
    setTimeout(() => box.remove(), 220);
  }, 3600);
}

/* ------------------------------------------------------------------ 连接状态 */

let connEl = null;

function connBar() {
  if (!connEl) {
    connEl = el("div", "conn-bar");
    document.body.appendChild(connEl);
  }
  return connEl;
}

function markDown() {
  const c = S.conn;
  if (!c.down) {
    c.down = true;
    c.since = Date.now();
    c.fails = 0;
  }
  c.fails += 1;
  const secs = Math.max(1, Math.round((Date.now() - c.since) / 1000));
  const bar = connBar();
  bar.className = "conn-bar down show";
  bar.innerHTML = iconHtml("bi-wifi-off") +
    `<div class="conn-text"><b>与服务断开</b>` +
    `<span>正在重连 · 已断开 ${secs} 秒${S.busy ? " · 任务仍在服务端继续跑" : ""}</span></div>`;
}

function markUp() {
  const c = S.conn;
  if (!c.down) return;
  c.down = false;
  // 服务可能已经重启过，版本号对不上就会一直「没变化」。断连恢复后强制全量拉一次，
  // 这是唯一能保证两头一定对齐的时机（比逐字段猜哪里不同可靠）。
  S.v = null;
  S.logSeq = 0;
  S.cSeq = 0;
  const bar = connBar();
  bar.innerHTML = iconHtml("bi-wifi") +
    `<div class="conn-text"><b>已重新连接</b><span>状态已同步</span></div>`;
  bar.className = "conn-bar up show";
  setTimeout(() => { if (!S.conn.down) bar.classList.remove("show"); }, 2400);
}

/* ------------------------------------------------------------------ 轮询 */

// 轮询的定时器留着句柄：用户在终端敲了命令、提交了任务，要能立刻催一次，
// 否则最长要等 1.2 秒才看到自己的命令被接收。
let loopTimer = null;

function scheduleLoop(ms) {
  clearTimeout(loopTimer);
  loopTimer = setTimeout(loop, Math.max(40, ms));
}

async function loop() {
  let delay = POLL_IDLE;
  try {
    const q = `?v=${S.v == null ? -1 : S.v}&log=${S.logSeq}&c=${S.cSeq}`;
    const r = await fetch(`/api/state${q}`, { cache: "no-store" });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = await r.json();
    markUp();
    if (d.reset) {
      S.v = null;
      S.logSeq = 0;
      panelState.clear();
      for (const [, pz] of panes) pz.root.remove();
      panes.clear();
      contentEl.innerHTML = "";
      if (logEl) logEl.innerHTML = "";
    }
    if (d.view) {
      S.v = d.v;
      render(d.view);
      delay = d.view.job && d.view.job.running ? POLL_BUSY : POLL_IDLE;
    }
    if (d.log && d.log.lines && d.log.lines.length) {
      appendLog(d.log.lines);
      S.logSeq = d.log.seq;
      delay = Math.min(delay, POLL_BUSY);
    }
    if (d.console) {
      applyConsole(d.console);
      if (d.console.lines && d.console.lines.length) delay = Math.min(delay, POLL_BUSY);
    }
    (d.toasts || []).forEach(toast);
    if (d.view && d.view.job) S.busy = !!d.view.job.running;
    if (!S.booted && d.view) {
      S.booted = true;
      bootEl.classList.add("gone");
      setTimeout(() => bootEl.remove(), 300);
    }
  } catch (e) {
    markDown();
    delay = 1500;
    if (!S.booted) bootEl.lastElementChild.textContent = "本地服务未响应，正在重试…";
  }
  scheduleLoop(delay);
}

/* ------------------------------------------------------------------ 顶栏 / 品牌 */

function renderBrand(app) {
  const mark = document.getElementById("brandMark");
  const title = document.getElementById("brandTitle");
  const sub = document.getElementById("brandSub");
  if (mark) mark.innerHTML = iconHtml(app.icon || "bi-grid-1x2");
  if (title) title.textContent = app.name || "Studio";
  if (sub) sub.textContent = app.subtitle || "";
}

function renderTopbar(app) {
  const bar = topEl;
  if (!bar) return;
  const cur = currentPage();
  const badges = (app.badges || []).map((b) => {
    const cls = ["pill", b.tone || "", b.mono ? "mono" : ""].join(" ").trim();
    const ic = b.icon ? iconHtml(b.icon) : "";
    return `<span class="${cls}">${ic}<span class="pill-text">${esc(b.text)}</span></span>`;
  }).join("");
  // 顶栏的全局保存：设置拆成好几页以后，「保存」不能只长在某一页上。
  // 有未保存的改动时它变主色，用户一眼看得见还有东西没存。
  const save = app.save || null;
  const dirty = dirtyPages().size > 0;
  const saveHtml = save
    ? `<button type="button" class="btn ${dirty ? "primary" : "outline"} sm top-save" id="topSave"`
      + ` title="${dirty ? "有未保存的改动，点击保存全部设置" : "把所有设置一次存下来"}">`
      + `${iconHtml(save.icon || "bi-check2")}`
      + `<span class="top-save-text">${esc(save.label || "保存设置")}</span></button>`
    : "";
  const html = `
    <button class="icon-btn menu-btn" id="menuBtn" type="button" aria-label="打开导航"
            aria-controls="sidebar" aria-expanded="false">${iconHtml("bi-list")}</button>
    <div class="top-title">
      <div class="top-title-main">${esc(cur ? (cur.label || cur.id) : (app.name || "Studio"))}</div>
      <div class="top-title-sub">${esc(app.subtitle || "")}</div>
    </div>
    ${saveHtml}
    <div class="badges">${badges}</div>`;
  if (bar.dataset.sig !== html) {
    bar.dataset.sig = html;
    bar.innerHTML = html;
    const btn = bar.querySelector("#menuBtn");
    if (btn) btn.onclick = () => setDrawer(!sideEl.classList.contains("is-open"));
    const sv = bar.querySelector("#topSave");
    if (sv && save) sv.onclick = () => saveSettings({ id: save.id, scope: "all" }, "*", sv);
  }
  if (app.name && document.title !== app.name) document.title = app.name;
}

/* 侧栏底部：版本号 + 任务状态。任务在跑的时候，导航旁边就得有个提示，
   否则用户切到别的页就不知道后台还在跑。 */
function renderSideFoot(app) {
  if (!footEl) return;
  const job = (S.view && S.view.job) || {};
  const bits = [];
  if (job.running) {
    bits.push(`<span class="foot-run">${iconHtml("bi-arrow-repeat")}任务运行中</span>`);
  }
  if (app.version) bits.push(`<span class="foot-ver">v${esc(app.version)}</span>`);
  const html = bits.join("");
  if (footEl.dataset.sig !== html) {
    footEl.dataset.sig = html;
    footEl.innerHTML = html;
  }
}

/* ------------------------------------------------------------------ 导航 */

/* 导航项：宿主给的一串 {id,label,icon,group?,disabled?}。
   宿主没给就补一个「工作台」，这样单页的老宿主也能用同一套外壳。 */
function syncPages(view) {
  let pages = (view.pages || []).filter((p) => p && p.id);
  if (!pages.length) pages = [{ id: "home", label: "工作台", icon: "bi-house" }];
  S.pages = pages;
  const ids = pages.map((p) => p.id);
  if (!S.page || !ids.includes(S.page)) {
    let remembered = "";
    try { remembered = localStorage.getItem("velluwork.page") || ""; } catch (e) { /* 忽略 */ }
    S.page = ids.includes(remembered) ? remembered : ids[0];
  }
}

function currentPage() {
  const pages = S.pages || [];
  if (!pages.length) return null;
  return pages.find((p) => p.id === S.page) || pages[0];
}

/* 面板归属：空 = 第一页；"*" = 横跨所有页（横幅）。 */
function pageOf(p) {
  if (p.page === "*") return "*";
  const pages = S.pages || [];
  return p.page || (pages.length ? pages[0].id : "");
}

/* 一页默认只有一列：卡片按宿主给的顺序从上往下排，不再分「左栏 / 主区」两列。
   两列会把内容挤成窄条（手机上更明显），一类的卡片各自占一页反而清爽。
   确实需要并排的宿主可以在导航项上写 "split": true，旧的两列布局照旧。 */
function pageSplit(pageId) {
  const page = (S.pages || []).find((p) => p.id === pageId);
  return !!(page && page.split);
}

function renderNav(pages) {
  const nav = navEl;
  if (!nav) return;
  const cur = currentPage();
  const dirty = dirtyPages();
  let html = "";
  let group = null;
  for (const p of pages) {
    const g = p.group || "";
    if (g !== group) {
      if (g) html += `<div class="nav-group">${esc(g)}</div>`;
      group = g;
    }
    const on = cur && p.id === cur.id;
    const dis = p.disabled ? " is-disabled" : "";
    const badge = p.badge ? `<span class="nav-badge">${esc(p.badge)}</span>` : "";
    const tag = p.disabled ? `<span class="nav-tag">未启用</span>` : "";
    // 这一页有改过没存的东西 → 挂个小点。用户切走之前能看见还欠着一次保存。
    const dot = dirty.has(p.id) ? `<span class="nav-dot" title="有未保存的改动"></span>` : "";
    html += `<button type="button" class="nav-item${on ? " is-on" : ""}${dis}" data-nav="${esc(p.id)}"`
      + `${on ? ' aria-current="page"' : ""}>`
      + `${p.icon ? iconHtml(p.icon) : ""}<span class="nav-label">${esc(p.label || p.id)}</span>`
      + `${dot}${badge}${tag}</button>`;
  }
  if (nav.dataset.sig !== html) {
    nav.dataset.sig = html;
    nav.innerHTML = html;
    for (const b of nav.querySelectorAll(".nav-item")) {
      b.onclick = () => selectPage(b.dataset.nav);
    }
  }
}

/* 哪些页有未保存的改动。依据是面板状态里的 dirty 标记——
   用户动过输入框就标上，存完（clearDirty）再清掉。 */
function dirtyPages() {
  const out = new Set();
  for (const [, st] of panelState) {
    if (st && st.dirty && st.page && st.page !== "*") out.add(st.page);
  }
  return out;
}

/* 用户动过这块表单 → 记成「未保存」：导航项挂个小点，顶栏的保存按钮变主色。
   只有设置表算——临时表单（补录模型那种）的值靠它自己的按钮提交，
   不该让人以为还欠一次「保存设置」。 */
function markDirty(p, st) {
  if (!st || st.dirty) return;
  if (!isSettingsPanel(p)) return;
  st.dirty = true;
  renderNav(S.pages);
  renderTopbar((S.view && S.view.app) || {});
}

/* 存完了：把这几块表单的「未保存」标记清掉。 */
function clearDirty(ids) {
  const list = !ids ? [] : (ids === "*" || (Array.isArray(ids) && ids.includes("*"))
    ? formPanelIds() : (Array.isArray(ids) ? ids : [ids]));
  for (const id of list) {
    const st = panelState.get(id);
    if (st) st.dirty = false;
  }
  renderNav(S.pages);
  renderTopbar((S.view && S.view.app) || {});
}

function selectPage(id) {
  if (!id || id === S.page) { closeDrawer(); return; }
  S.page = id;
  try { localStorage.setItem("velluwork.page", id); } catch (e) { /* 忽略 */ }
  applyPageVisibility();
  renderNav(S.pages);
  renderTopbar((S.view && S.view.app) || {});
  closeDrawer();
  window.scrollTo({ top: 0, behavior: "auto" });
}

/* 抽屉（移动端）：导航默认收在屏幕外，菜单键拉出来。 */
function setDrawer(open) {
  if (!sideEl) return;
  sideEl.classList.toggle("is-open", open);
  if (scrimEl) scrimEl.hidden = !open;
  document.body.style.overflow = open ? "hidden" : "";
  const btn = topEl && topEl.querySelector("#menuBtn");
  if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
}

function closeDrawer() {
  if (sideEl && sideEl.classList.contains("is-open")) setDrawer(false);
}

/* ------------------------------------------------------------------ 面板调度 */

/* 一页一块 .pane：横幅区 + 左右两列 + 底部整宽区。
   页签切换时**不从 DOM 里摘**，只加一个 off 类：
   摘掉的话，用户在设置页填了一半切回工作页，内容就没了；跨面板取值
   （开始按钮要读别的表单的值）也会读不到——那才是真 bug。 */
function paneFor(pageId) {
  let pz = panes.get(pageId);
  if (pz) return pz;
  const root = el("section", "pane");
  root.dataset.page = pageId;
  const bar = el("div", "pane-bar");
  const top = el("div", "pane-top");
  const cols = el("div", "pane-cols");
  const rail = el("div", "pane-rail");
  const main = el("div", "pane-main");
  cols.appendChild(rail);
  cols.appendChild(main);
  const bottom = el("div", "pane-bottom");
  root.appendChild(bar);
  root.appendChild(top);
  root.appendChild(cols);
  root.appendChild(bottom);
  contentEl.appendChild(root);
  pz = { root, bar, top, cols, rail, main, bottom };
  panes.set(pageId, pz);
  return pz;
}
function refreshPaneColumns(pz) {
  const hasRail = pz.rail.childElementCount > 0;
  const hasMain = pz.main.childElementCount > 0;
  const split = pz.cols.classList.contains("split");
  if (!split) {
    // 单列：左栏那一块不参与排版，面板都在主列里按顺序排
    pz.rail.innerHTML = "";
    pz.cols.classList.remove("only-rail", "only-main");
    pz.cols.classList.toggle("empty", !hasMain);
    return;
  }
  pz.cols.classList.toggle("only-rail", hasRail && !hasMain);
  pz.cols.classList.toggle("only-main", !hasRail && hasMain);
  pz.cols.classList.toggle("empty", !hasRail && !hasMain);
}

/* 空页：给一块说明卡片，别让用户以为页面坏了。 */
function updatePaneEmpty(pz, pageId) {
  const page = (S.pages || []).find((p) => p.id === pageId);
  const hasAny = pz.top.childElementCount || pz.rail.childElementCount
    || pz.main.childElementCount || pz.bottom.childElementCount;
  let box = pz.root.querySelector(".pane-empty");
  if (hasAny) {
    if (box) box.remove();
    return;
  }
  if (!box) {
    box = el("div", "pane-empty");
    pz.root.appendChild(box);
  }
  const off = !!(page && page.disabled);
  const text = (page && page.empty)
    || (off ? "这一项先留着：设置项已经按分类拆到上面的导航里了，功能以后再开。"
            : "这一页暂时没有内容。");
  box.innerHTML = iconHtml(off ? "bi-tools" : "bi-inbox")
    + `<div class="pe-title">${esc((page && page.label) || "这一页")}${off ? " · 暂未启用" : " · 暂无内容"}</div>`
    + `<div class="pe-text">${esc(text)}</div>`;
}

function applyPageVisibility() {
  const cur = currentPage();
  const curId = cur ? cur.id : "";
  for (const [id, pz] of panes) {
    pz.root.classList.toggle("off", id !== curId);
  }
  for (const [id, pz] of panes) updatePaneEmpty(pz, id);
}

function render(view) {
  S.view = view;
  syncPages(view);
  renderBrand(view.app || {});
  renderTopbar(view.app || {});
  renderNav(S.pages);
  // 每一页都先建好：作业控制条可能落在没有面板的页上
  for (const p of S.pages) {
    const pz = paneFor(p.id);
    pz.cols.classList.toggle("split", !!p.split);
  }

  const globalTop = el("div", "pane-top");
  const panels = view.panels || [];
  const seen = new Set();

  for (const p of panels) {
    seen.add(p.id);
    const owner = pageOf(p);
    const pz = paneFor(owner === "*" ? (currentPage() || { id: "home" }).id : owner);
    const container = owner === "*"
      ? globalTop
      : (p.col === "full-top" ? pz.top
        : p.col === "full" ? pz.bottom
          : (pageSplit(pz.root.dataset.page) && p.col === "left") ? pz.rail
            : pz.main);

    const st = panelState.get(p.id) || { hash: null, fields: {}, root: null, dirty: false };
    panelState.set(p.id, st);
    // 记住这块面板属于哪一页：未保存的小点要挂到对应的导航项上
    st.page = owner === "*" ? "" : owner;

    const sig = sigFor(p);
    const bare = p.type === "notice" || (p.type === "html" && p.card === false);
    if (!st.root) {
      st.root = el("div", bare ? "panel" : "panel card");
      st.root.dataset.pid = p.id;
    } else {
      // 只增删 card 这一枚类名。以前这里是整串 className 赋值，任何一次带新版本的轮询
      // 都会把 is-collapsible / is-collapsed 一起抹掉——任务一跑，收好的面板全弹开。
      st.root.classList.toggle("card", !bare);
    }
    if (st.root.parentNode !== container) container.appendChild(st.root);

    if (st.hash !== sig || st.type !== p.type) {
      // 进度面板重建时，日志框会被 innerHTML="" 摘下来再挂回去，滚动位置会归零。
      // 记住它原来贴不贴底，重建后还原——否则跑完一批，日志框停在最顶上。
      if (st.type === "progress" && logEl && logEl.parentNode && st.root.contains(logEl)) {
        st.logAtBottom = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 24;
        st.logScroll = logEl.scrollTop;
      }
      st.hash = sig;
      st.type = p.type;
      // 重建 = 字段结构变了，控件是按服务端的值重新建的：
      // 用户刚才那些没保存的改动已经随旧控件一起没了，「未保存」标记也该清掉
      st.dirty = false;
      st.root.innerHTML = "";
      RENDER[p.type] ? RENDER[p.type](p, st, st.root) : (st.root.textContent = `未知面板类型：${p.type}`);
      wireCollapse(p, st);
      if (p.type === "progress" && logEl && st.logAtBottom != null) {
        logEl.scrollTop = st.logAtBottom ? logEl.scrollHeight : st.logScroll;
      }
    } else if (UPD[p.type]) {
      UPD[p.type](p, st);
    }
    applyValues(p, st);
    syncDisabled(p, st);
  }

  // 横跨所有页的横幅：单独一块，放在所有页之前
  const oldGlobal = contentEl.querySelector(":scope > .pane-top");
  if (oldGlobal) oldGlobal.remove();
  if (globalTop.childElementCount) contentEl.insertBefore(globalTop, contentEl.firstChild);

  for (const [id, st] of panelState) {
    if (!seen.has(id) && st.root) { st.root.remove(); panelState.delete(id); }
  }
  for (const [, pz] of panes) refreshPaneColumns(pz);
  applyPageVisibility();
  renderJobbar();
  renderSideFoot(view.app || {});
}

/* 表单值回填：只更新下拉/镜像与从未被用户改过的控件，避免打字被覆盖 */
function applyValues(p, st) {
  if (p.type !== "form" || !p.fields) return;
  // 服务端只在显式推值时才回填（apply 计数器变了）。否则用户改了下拉框、还没提交，
  // 任何一次无关的重绘都会把它拽回旧值——这是表单最气人的那种 bug。
  const force = p.apply !== st.apply;
  st.apply = p.apply;
  for (const f of p.fields) {
    const h = st.fields[f.key];
    if (!h) continue;
    if (f.type === "mirror") {
      h.preview.textContent = f.preview || "";
      h.preview.classList.toggle("bad", !!f.preview_bad);
      if (!force) continue;
      if (h.onBox) {
        const want = f.enabled !== false;
        if (h.onBox.checked !== want) { h.onBox.checked = want; h.sync(); }
      }
      const isPreset = (f.presets || []).some((x) => x.value === f.value);
      const wantSel = isPreset ? f.value : (f.allow_custom === false ? "" : CUSTOM);
      const wantCustom = f.value || "";
      // 宿主推了值进来（比如自动选了最快的镜像），界面上现在显示的是新值，
      // 配置文件里还是旧的 → 这一页欠着一次保存
      const changed = h.sel.value !== wantSel || (!isPreset && h.custom.value !== wantCustom);
      h.sel.value = wantSel;
      if (!isPreset) h.custom.value = wantCustom;
      if (changed) markDirty(p, st);
      continue;
    }
    if (!force || document.activeElement === h.el) continue;
    const before = h.type === "bool" ? String(!!h.el.checked) : String(h.el.value ?? "");
    if (h.type === "bool") h.el.checked = !!f.value;
    else h.el.value = f.value ?? "";
    const after = h.type === "bool" ? String(!!h.el.checked) : String(h.el.value ?? "");
    // 同上：宿主推值（套用预设、恢复默认）也是「改了还没存」
    if (before !== after) markDirty(p, st);
  }
  if (st.refreshSummary && st.root && st.root.classList.contains("is-collapsed")) st.refreshSummary();
}

function syncDisabled(p, st) {
  const running = !!(S.view && S.view.job && S.view.job.running);
  if (p.type === "console" && st.el) {
    // 任务中心是单任务的：转写正在跑的时候终端也不该让人敲，否则两条命令抢同一个进程
    st.el.inp.disabled = running;
    st.root.classList.toggle("term-busy", running);
  }
  if (p.type === "form") {
    const submit = st.root.querySelector("[data-submit]");
    if (submit) submit.disabled = running && submit.dataset.kind === "job";
    st.root.querySelectorAll("[data-ctl]").forEach((b) => { b.disabled = !running; });
  }
  st.root.querySelectorAll("[data-needs-idle]").forEach((b) => { b.disabled = running; });
}

/* 面板指纹。进度面板只比结构——它的数字每秒变十几次，整块重建会把日志的滚动位置
   一起打回顶部，用户就看到日志「卡」在最上面不动了。 */
function sigFor(p) {
  if (p.type === "progress") {
    return JSON.stringify({ id: p.id, col: p.col, title: p.title,
                            ol: p.overall_label, cl: p.current_label,
                            sl: (p.stats || []).map((s) => s.label) });
  }
  // 终端：seq 每追加一行就变，若进了指纹，每行输出都会把整个终端重建一遍
  // （输出清空 + 重拉全量），看起来就是「终端一直闪」。只比结构。
  if (p.type === "console") {
    return JSON.stringify({ id: p.id, col: p.col, title: p.title, hint: p.hint,
                            prompt: p.prompt, cwd: p.cwd, ph: p.placeholder });
  }
  // value / apply 不进指纹：value 变了不该重建 DOM（会把正在输入的字冲掉），
  // 改值走 apply 计数器 + applyValues 强制回填，见 applyValues 的说明。
  return JSON.stringify(p, (k, v) => (k === "value" || k === "apply" ? undefined : v));
}

/* 结构不变时只更新数值 */
const UPD = {
  /* 终端：宿主可能用 set_command() 塞了新命令（改了表单参数），也可能任务在跑要锁输入。
     用户正在打字时不覆盖——和表单同一个道理。 */
  console(p, st) {
    if (!st.el) return;
    if (document.activeElement !== st.el.inp && (p.value || "") !== st.el.inp.value) {
      st.el.inp.value = p.value || "";
    }
    st.el.prompt.textContent = p.prompt || ">";
    st.el.prefix = p.prompt || ">";
    st.el.inp.placeholder = p.placeholder || "";
  },

  progress(p, st) {
    if (!st.el) return;
    st.el.status.textContent = p.status || "就绪";
    st.el.attach.textContent = p.attach || "";
    st.el.overall.style.width = pct(p.overall);
    st.el.overallPct.textContent = pct(p.overall);
    st.el.overallText.textContent = p.overall_text || "";
    st.el.current.style.width = pct(p.current);
    st.el.currentPct.textContent = pct(p.current);
    st.el.currentText.textContent = p.current_text || "";
    if (st.el.stats) {
      (p.stats || []).forEach((s, i) => {
        const n = st.el.stats[i];
        if (!n) return;
        n.textContent = s.value ?? "";
        n.className = `stat-num ${s.tone || ""}`.trim();
      });
    }
  },
};

/* ------------------------------------------------------------------ 作业控制条 */

/* 作业控制条：开始 / 停止 / 强制停止 + 任务状态。
   为什么放框架层而不是让宿主自己拼按钮：停止和强制停止走的是任务中心的两个接口，
   状态（跑没跑、跑了多久）也只有任务中心知道。宿主只要声明「开始」是哪个任务。 */
function jobbarPage(spec) {
  const pages = S.pages || [];
  const id = spec.page || (pages.length ? pages[0].id : "home");
  return id;
}

const JOB_LABEL = {
  running: "运行中", done: "已完成", failed: "失败",
  cancelled: "已取消", stopped: "已强制停止", interrupted: "已中断",
};

function elapsedText(job) {
  if (!job || !job.started) return "";
  const secs = Math.max(0, Math.floor(Date.now() / 1000 - job.started));
  return humanSpan(secs);
}

function humanSpan(secs) {
  if (secs < 60) return `${secs} 秒`;
  const m = Math.floor(secs / 60);
  if (m < 60) return `${m} 分 ${secs % 60} 秒`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}

/* 任务结束后的那一行：说清楚「跑完了没有、用了多久」，而不是又变回「等待任务」——
   用户刚看到进度条停下来，这里就给不出下文，就只能盯着空白的进度条猜。 */
function jobbarSub(job, status) {
  if (status === "running") {
    return `已用 <span class="jb-elapsed">${esc(elapsedText(job))}</span> · 任务在服务端跑，关掉页面也不影响`;
  }
  if (!job || !job.id) return "等待任务";
  const used = job.started && job.finished ? humanSpan(Math.max(0, Math.round(job.finished - job.started))) : "";
  if (status === "done") return used ? `上次任务用时 ${used}` : "上次任务已完成";
  if (status === "failed") return job.message ? `失败：${job.message}` : "上次任务失败";
  if (status === "cancelled") return "上次任务已取消（已完成的产物保留）";
  if (status === "stopped") return "上次任务被强制停止";
  if (status === "interrupted") return "上次任务中断了";
  return "等待任务";
}

function jobbarHtml(spec) {
  const job = (S.view && S.view.job) || {};
  const running = !!job.running;
  const status = running ? "running" : (job.status || "idle");
  const label = JOB_LABEL[status] || "就绪";
  const tone = status === "running" ? "run"
    : status === "done" ? "done"
      : (status === "failed" || status === "stopped") ? "fail"
        : (status === "cancelled" || status === "interrupted") ? "warn" : "";
  const title = running ? `${label} · ${job.title || "任务"}`
    : (job.title ? `${label} · ${job.title}` : label);
  const sub = jobbarSub(job, status);

  const start = spec.start || {};
  const startBtn = start.id
    ? `<button type="button" class="btn primary" data-jobbar="start"${running ? " disabled" : ""}>`
      + `${iconHtml(start.icon || "bi-play-fill")}${esc(start.label || "开始")}</button>`
    : "";

  return `<div class="jobbar-inner">
      <div class="jobbar-state">
        <span class="job-dot ${tone}"></span>
        <div>
          <div class="jobbar-title">${esc(title)}</div>
          <div class="jobbar-sub">${sub}</div>
        </div>
      </div>
      <div class="jobbar-acts">
        ${startBtn}
        <button type="button" class="btn warn" data-jobbar="cancel"${running ? "" : " disabled"}>
          ${iconHtml("bi-pause-circle")}停止</button>
        <button type="button" class="btn danger" data-jobbar="hard"${running ? "" : " disabled"}>
          ${iconHtml("bi-stop-fill")}强制停止</button>
      </div>
    </div>`
    + (spec.hint ? `<div class="jobbar-hint">${esc(spec.hint)}</div>` : "");
}

function renderJobbar() {
  const spec = (S.view && S.view.jobbar) || null;
  const want = spec && spec.start ? jobbarPage(spec) : null;
  for (const [id, pz] of panes) {
    if (id !== want) {
      pz.bar.className = "pane-bar";
      pz.bar.innerHTML = "";
      pz.bar.hidden = true;
      continue;
    }
    pz.bar.className = "pane-bar jobbar";
    pz.bar.hidden = false;
    pz.bar.innerHTML = jobbarHtml(spec);
  }
}

/* 已用时长要自己走：任务状态是服务端给的，但秒数得本地每秒更新一次。 */
function tickElapsed() {
  const job = (S.view && S.view.job) || {};
  if (!job.running) return;
  const n = contentEl.querySelector(".jb-elapsed");
  if (n) n.textContent = elapsedText(job);
}

/* ------------------------------------------------------------------ 各类面板 */

const RENDER = {
  /* 检查项：一行一件事，绿/黄/红点 + 一句话 + 可选修复按钮 */
  checks(p, st, root) {
    root.appendChild(cardHead(p));
    const rows = el("div", "rows");
    const items = p.items || [];
    if (!items.length) rows.appendChild(el("div", "empty", "尚未检测"));
    for (const it of items) {
      const row = el("div", "row");
      row.innerHTML = `
        <span class="dot ${esc(it.status || "")}"></span>
        <div class="row-body">
          <div class="row-label"><span>${esc(it.label)}</span>${it.tag ? `<span class="tag">${esc(it.tag)}</span>` : ""}</div>
          <div class="row-detail">${esc(it.detail || "")}</div>
        </div>`;
      if (it.action) {
        const b = el("button", "btn ghost sm row-act");
        b.innerHTML = `${iconHtml("bi-wrench-adjustable")}${esc(it.action_label || "修复")}`;
        b.onclick = () => runActionButton(it.action, {}, b);
        row.appendChild(b);
      }
      rows.appendChild(row);
    }
    root.appendChild(rows);
    if (p.actions && p.actions.length) root.appendChild(buttonRow(p.actions));
  },

  /* 通用列表：资产、更新、仓库…… 状态点 + 主文 + 明细 + 右侧值/按钮 */
  list(p, st, root) {
    root.appendChild(cardHead(p));
    const rows = el("div", "rows");
    const items = p.items || [];
    if (!items.length) rows.appendChild(el("div", "empty", esc(p.empty || "暂无内容")));
    for (const it of items) {
      const row = el("div", "row");
      const dot = it.status ? `<span class="dot ${esc(it.status)}"></span>` : "";
      row.innerHTML = `
        ${dot}
        <div class="row-body">
          <div class="row-label"><span>${esc(it.label)}</span>${it.tag ? `<span class="tag">${esc(it.tag)}</span>` : ""}</div>
          ${it.detail ? `<div class="row-detail">${esc(it.detail)}</div>` : ""}
        </div>`;
      if (it.actions && it.actions.length) {
        // 一行多按钮：模型清单这类「选用 / 试跑 / 删除」共存的列表用。
        // 每个按钮自带 id 和 params，没带 params 的继承行上的 params。
        const acts = el("div", "row-acts");
        for (const a of it.actions) {
          const b = el("button", `btn ${a.style || "ghost"} sm row-act${a.icon_only ? " icon-only" : ""}`);
          if (a.icon) b.innerHTML = `${iconHtml(a.icon)}${a.icon_only ? "" : esc(a.label || "")}`;
          else b.textContent = a.label || "处理";
          if (a.tooltip) b.title = a.tooltip;
          else if (a.icon_only) b.title = a.label || "";
          b.disabled = !!a.disabled;
          // 行上的 params 给 id，按钮自己的 params 给方向等附加参数；合并后传后端。
          const bp = Object.assign({}, it.params || {}, a.params || {});
          b.onclick = () => (a.kind === "job" ? startJob(a.id, bp, b) : runActionButton(a.id, bp, b));
          acts.appendChild(b);
        }
        row.appendChild(acts);
      } else if (it.action) {
        const b = el("button", "btn ghost sm row-act");
        b.innerHTML = `${esc(it.action_label || "处理")}`;
        b.onclick = () => (it.kind === "job" ? startJob(it.action, it.params || {}, b)
                                            : runActionButton(it.action, it.params || {}, b));
        row.appendChild(b);
      } else if (it.value) {
        row.appendChild(el("span", "row-value", esc(it.value)));
      }
      rows.appendChild(row);
    }
    root.appendChild(rows);
    if (p.actions && p.actions.length) root.appendChild(buttonRow(p.actions));
    if (p.hint) root.appendChild(el("div", "card-hint", esc(p.hint)));
  },

  /* 表单：输入 + 提交。设置、任务参数、文件选择共用这一个块 */
  form(p, st, root) {
    root.appendChild(cardHead(p));
    const fields = el("div", "fields");
    // 用户动过输入框 → 这块表单记成「未保存」：导航项挂个小点，
    // 顶栏的保存按钮变主色。回填是程序写的值，不算改动（不触发事件）。
    fields.addEventListener("input", () => markDirty(p, st));
    fields.addEventListener("change", () => markDirty(p, st));
    st.fields = {};
    for (const f of p.fields || []) fields.appendChild(buildField(p, f, st));
    root.appendChild(fields);

    if (p.submit) {
      const row = el("div", "card-foot");
      const b = el("button", `btn ${p.submit.style || "primary"} wide`);
      b.dataset.submit = "1";
      b.dataset.kind = p.submit.kind || "act";
      b.innerHTML = `${iconHtml(p.submit.icon || (b.dataset.kind === "job" ? "bi-play-fill" : "bi-check2"))}${esc(p.submit.label || "执行")}`;
      b.onclick = async () => {
        const params = paramsFor(p.submit, p, st);
        if (p.submit.kind === "job") await startJob(p.submit.id, params, b);
        else await runActionButton(p.submit.id, params, b, p.submit);
      };
      row.appendChild(b);
      for (const extra of p.submit.extra || []) {
        const eb = makeButton(extra, p, st);
        row.appendChild(eb);
      }
      root.appendChild(row);
    }

    if (p.buttons && p.buttons.length) {
      const row = el("div", "card-foot");
      for (const b of p.buttons) row.appendChild(makeButton(b, p, st));
      root.appendChild(row);
    }
    if (p.hint) root.appendChild(el("div", "card-hint", esc(p.hint)));
  },

  /* 进度：统计格 + 两条条 + 状态 + 日志槽。结构只建一次，之后由 UPD.progress 改数值。 */
  progress(p, st, root) {
    const head = el("div", "card-head");
    // 标题在左、状态在右：一行说清「这是哪块 + 现在什么状态」
    if (p.title) head.appendChild(el("span", "card-title", esc(p.title)));
    const status = el("div", "prog-status", esc(p.status || "就绪"));
    const attach = el("div", "prog-attach", esc(p.attach || ""));
    const right = el("div", "prog-right");
    right.appendChild(status);
    right.appendChild(attach);
    head.appendChild(right);
    root.appendChild(head);

    // 统计格：数字每秒在变，所以只建一次，值走 UPD（labels 变了才会重建，见 sigFor）
    let statNums = null;
    if (p.stats && p.stats.length) {
      const strip = el("div", "prog-stats");
      for (const s of p.stats) {
        const box = el("div", "prog-stat");
        box.innerHTML = `<div class="stat-num ${esc(s.tone || "")}">${esc(s.value ?? "")}</div>`
          + `<div class="stat-cap">${esc(s.label || "")}</div>`;
        strip.appendChild(box);
      }
      root.appendChild(strip);
      statNums = [...strip.querySelectorAll(".stat-num")];
    }

    const mk = (label, val, text, thin) => {
      const box = el("div");
      box.innerHTML = `
        <div class="prog-label"><span>${esc(label)}</span><span class="pct">${pct(val)}</span></div>
        <div class="bar ${thin ? "thin" : ""}"><i></i></div>
        <div class="bar-text">${esc(text || "")}</div>`;
      const bar = box.querySelector("i");
      bar.style.width = pct(val);
      return { box, bar, pctEl: box.querySelector(".pct"), textEl: box.querySelector(".bar-text") };
    };
    const ov = mk(p.overall_label || "总进度", p.overall, p.overall_text, false);
    root.appendChild(ov.box);
    const cur = mk(p.current_label || "当前任务", p.current, p.current_text, true);
    cur.box.style.marginTop = "7px";
    root.appendChild(cur.box);

    const slot = el("div", "log-slot");
    root.appendChild(slot);
    ensureLog();
    if (logEl.parentNode !== slot) slot.appendChild(logEl);

    st.el = {
      status, attach, stats: statNums,
      overall: ov.bar, overallPct: ov.pctEl, overallText: ov.textEl,
      current: cur.bar, currentPct: cur.pctEl, currentText: cur.textEl,
    };
  },

  /* 结果：卡片列表，正文可以是 html / table / image / text */
  results(p, st, root) {
    root.appendChild(cardHead(p));
    const box = el("div", "results");
    const items = p.items || [];
    if (!items.length) box.appendChild(el("div", "empty", esc(p.empty || "尚无结果")));
    for (const r of items) {
      const card = el("div", "result");
      const chips = (r.meta || []).map((m) => `<span class="chip ${esc(m.tone || "")}">${esc(m.text)}</span>`).join("");
      const links = (r.links || []).map((l) =>
        `<a class="btn ghost sm" href="${esc(l.href)}" ${l.download ? "download" : ""} target="_blank" rel="noopener">${iconHtml(l.icon || "bi-box-arrow-up-right")}${esc(l.label)}</a>`
      ).join("");
      card.innerHTML = `
        <div class="result-head">
          <span class="result-name">${esc(r.name)}</span>
          ${chips}
          ${links ? `<span class="result-links">${links}</span>` : ""}
        </div>`;
      if (r.body) card.appendChild(renderBody(r.body));
      box.appendChild(card);
    }
    root.appendChild(box);
    if (p.actions && p.actions.length) root.appendChild(buttonRow(p.actions));
  },

  notice(p, st, root) {
    const n = el("div", `notice ${p.tone || "accent"}`);
    n.innerHTML = `
      ${iconHtml(p.icon || "bi-info-circle")}
      <div class="notice-body">
        <div class="notice-title">${esc(p.title || "")}</div>
        ${p.text ? `<div class="notice-text">${esc(p.text)}</div>` : ""}
      </div>`;
    if (p.actions && p.actions.length) {
      const acts = el("div", "notice-acts");
      for (const a of p.actions) acts.appendChild(makeButton(a, p, st));
      n.appendChild(acts);
    }
    root.appendChild(n);
  },

  html(p, st, root) {
    const box = el("div");
    if (p.card === false) box.innerHTML = p.html || "";
    else { root.appendChild(cardHead(p)); box.innerHTML = p.html || ""; }
    root.appendChild(box);
  },

  /* 终端：一行可编辑的命令 + 原样回来的输出。
     命令走任务中心（单任务），输出走独立游标 —— 结构只建一次，行靠增量追加。 */
  console(p, st, root) {
    root.appendChild(cardHead(p));
    const term = el("div", "term");
    const out = el("pre", "term-out");
    term.appendChild(out);

    const line = el("div", "term-line");
    const ps = el("span", "term-prompt", esc(p.prompt || ">"));
    line.appendChild(ps);
    const inp = el("input", "term-in");
    inp.type = "text";
    inp.placeholder = p.placeholder || "";
    inp.value = p.value || "";
    inp.spellcheck = false;
    inp.autocomplete = "off";
    line.appendChild(inp);
    term.appendChild(line);
    root.appendChild(term);
    if (p.hint) root.appendChild(el("div", "card-hint", esc(p.hint)));

    st.el = { out, inp, prompt: ps, prefix: p.prompt || ">" };
    st.hist = [];
    st.hi = 0;
    inp.onkeydown = (ev) => {
      if (ev.key === "Enter") {
        const cmd = inp.value.trim();
        if (!cmd) return;
        st.hist.push(cmd);
        st.hi = st.hist.length;
        inp.value = "";
        sendConsole(p, st, cmd);
        ev.preventDefault();
      } else if (ev.key === "ArrowUp") {
        if (!st.hist.length) return;
        st.hi = Math.max(0, st.hi - 1);
        inp.value = st.hist[st.hi] || "";
        ev.preventDefault();
      } else if (ev.key === "ArrowDown") {
        if (!st.hist.length) return;
        st.hi = Math.min(st.hist.length, st.hi + 1);
        inp.value = st.hist[st.hi] || "";
        ev.preventDefault();
      }
    };
    // 面板重建时本地那堆输出行已经跟着 DOM 一起没了，下一轮从头拉一遍
    S.cSeq = 0;
  },
};

/* 终端增量：只追加新行。贴底时才自动滚，用户翻上去看历史就别打扰他。 */
function appendTerm(st, lines) {
  const out = st.el && st.el.out;
  if (!out || !lines || !lines.length) return;
  const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 24;
  const frag = document.createDocumentFragment();
  for (const e of lines) {
    const row = el("div", `term-row ${esc(e.tone || "")}`);
    row.innerHTML = `<span class="term-text">${esc(e.text || "")}</span>`;
    frag.appendChild(row);
  }
  out.appendChild(frag);
  if (atBottom) out.scrollTop = out.scrollHeight;
}

function consolePanel() {
  const ps = (S.view && S.view.panels) || [];
  return ps.find((x) => x.type === "console") || null;
}

function applyConsole(c) {
  S.cSeq = c.seq;
  const p = consolePanel();
  const st = p ? panelState.get(p.id) : null;
  if (!st || !st.el) return;
  if (c.reset) st.el.out.innerHTML = "";
  appendTerm(st, c.lines);
}

async function sendConsole(p, st, cmd) {
  // 命令本身由服务端在 execute() 里回显（带时间戳），这里不重复打印。
  // 提交后立刻催一次轮询，用户感觉不到 1.2 秒的空窗。
  const res = await post("/api/run", { kind: "console", id: p.id, params: { command: cmd } });
  if (res.error) {
    appendTerm(st, [{ text: res.error, tone: "err" }]);
    toast({ text: res.error, tone: "warn" });
  }
  scheduleLoop(80);
}

function cardHead(p) {
  const h = el("div", "card-head");
  h.innerHTML = `<span class="card-title">${esc(p.title || "")}</span>`
    + (p.note ? `<span class="card-note">${esc(p.note)}</span>` : "");
  return h;
}

/* 可折叠面板：卡片头变成开关，折叠后只留一行摘要。
   折叠状态记在 localStorage（按面板 id）——不记的话，任何一次结构变化（自检刷新、
   进度状态切换）都会把它重新弹开，用户会以为自己的点击没生效。
   优先级：本地记忆 > 宿主给的 collapsed；但自检里有异常时强制展开——折叠着报红等于没报。 */
function wireCollapse(p, st) {
  const root = st.root;
  const head = root.querySelector(".card-head");
  if (!p.collapse || !head) {
    root.classList.remove("is-collapsible", "is-collapsed");
    st.refreshSummary = null;
    return;
  }
  // 首次渲染时把头部以外的内容收进 .card-body，之后折叠就是 display:none 一层
  if (!root.querySelector(":scope > .card-body")) {
    const body = el("div", "card-body");
    for (const node of [...root.childNodes]) if (node !== head) body.appendChild(node);
    root.appendChild(body);
  }
  root.classList.add("is-collapsible");

  const key = "sk.collapsed." + p.id;
  const remembered = localStorage.getItem(key);
  let collapsed = remembered === null ? !!p.collapsed : remembered === "1";
  if (p.type === "checks" && (p.items || []).some((i) => i.status === "fail")) collapsed = false;

  let sum = head.querySelector(".card-summary");
  if (!sum) {
    sum = el("span", "card-summary");
    head.appendChild(sum);
  }
  let chev = head.querySelector(".card-chevron");
  if (!chev) {
    chev = el("i", "bi bi-chevron-down card-chevron");
    head.appendChild(chev);
  }

  st.refreshSummary = () => { sum.textContent = collapsed ? summaryOf(p, st) : ""; };
  const apply = () => {
    root.classList.toggle("is-collapsed", collapsed);
    head.setAttribute("aria-expanded", collapsed ? "false" : "true");
    head.setAttribute("role", "button");
    head.setAttribute("tabindex", "0");
    st.refreshSummary();
  };
  head.onclick = (ev) => {
    if (ev.target.closest("button, a, input, select, textarea")) return;
    collapsed = !collapsed;
    localStorage.setItem(key, collapsed ? "1" : "0");
    apply();
  };
  head.onkeydown = (ev) => {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    if (ev.target.closest("button, a, input, select, textarea")) return;
    ev.preventDefault();
    head.click();
  };
  apply();
}

/* 折叠后那一行灰字：宿主给了 summary 就用，否则从当前控件值里凑两个最像样的。 */
function summaryOf(p, st) {
  if (p.summary) return p.summary;
  if (p.type === "checks" || p.type === "list") {
    const items = p.items || [];
    const bad = items.filter((i) => i.status === "fail").length;
    const warn = items.filter((i) => i.status === "warn").length;
    if (!items.length) return "尚未检测";
    if (!bad && !warn) return `${items.length} 项全部正常`;
    const bits = [];
    if (bad) bits.push(`${bad} 项异常`);
    if (warn) bits.push(`${warn} 项注意`);
    return bits.join("，");
  }
  if (p.type === "form") {
    const picked = [];
    for (const f of p.fields || []) {
      if (f.type === "bool" || f.type === "file" || f.type === "mirror") continue;
      const h = st.fields[f.key];
      let v = String((h && (h.el ? h.el.value : h.sel && h.sel.value)) ?? f.value ?? "").trim();
      if (!v) continue;
      // 下拉框显示它的文字标签（"名称"），不是提交用的值（"name"）
      if (f.type === "select") {
        const opt = (f.options || []).find((o) => o.value === v);
        if (opt && opt.label) v = opt.label;
      }
      picked.push(v.replace(/\s+/g, " ").slice(0, 28));
      if (picked.length === 2) break;
    }
    return picked.join(" · ");
  }
  return p.note || "";
}

function renderBody(body) {
  const box = el("div", "result-body");
  if (body.type === "html") box.innerHTML = body.html || "";
  else if (body.type === "image") box.innerHTML = `<img src="${esc(body.src)}" alt="">`;
  else if (body.type === "text") box.innerHTML = `<div class="mono-preview">${esc(body.text || "")}</div>`;
  else if (body.type === "table") {
    const cols = body.columns || [];
    const head = cols.map((c) => `<th>${esc(c)}</th>`).join("");
    const rows = (body.rows || []).map((r) =>
      `<tr>${r.map((c) => `<td class="${/^[\d.,%\s]+$/.test(String(c)) ? "num" : ""}">${esc(c)}</td>`).join("")}</tr>`
    ).join("");
    box.innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table>`;
  }
  return box;
}

/* ------------------------------------------------------------------ 字段 */

function buildField(p, f, st) {
  const wrap = el("div", "field");
  const label = el("label", "field-label", esc(f.label) + (f.optional ? ` <span class="opt">可选</span>` : ""));
  if (f.type !== "bool") wrap.appendChild(label);

  if (f.type === "select") {
    const sel = el("select");
    for (const o of f.options || []) {
      const op = el("option", null, esc(o.label));
      op.value = o.value;
      sel.appendChild(op);
    }
    sel.value = f.value;
    wrap.appendChild(sel);
    st.fields[f.key] = { el: sel, type: "select" };
  } else if (f.type === "number") {
    const inp = el("input");
    inp.type = "number";
    if (f.min != null) inp.min = f.min;
    if (f.max != null) inp.max = f.max;
    if (f.step != null) inp.step = f.step;
    inp.value = f.value ?? "";
    wrap.appendChild(inp);
    st.fields[f.key] = { el: inp, type: "number" };
  } else if (f.type === "bool") {
    const lab = el("label", "switch");
    const inp = el("input");
    inp.type = "checkbox";
    inp.checked = !!f.value;
    lab.appendChild(inp);
    lab.appendChild(el("span", null, esc(f.label)));
    wrap.appendChild(lab);
    st.fields[f.key] = { el: inp, type: "bool" };
  } else if (f.type === "textarea") {
    const ta = el("textarea");
    ta.value = f.value || "";
    ta.placeholder = f.placeholder || "";
    wrap.appendChild(ta);
    st.fields[f.key] = { el: ta, type: "text" };
  } else if (f.type === "file") {
    buildFileField(wrap, f, st);
  } else if (f.type === "mirror") {
    buildMirrorField(wrap, f, st);
  } else {
    const inp = el("input");
    inp.type = f.type === "password" ? "password" : "text";
    if (inp.type === "password") inp.autocomplete = "off";
    inp.value = f.value || "";
    inp.placeholder = f.placeholder || "";
    const row = el("div", "field-row");
    row.appendChild(inp);
    if (f.pick === "folder" || f.pick === "file") {
      const isFolder = f.pick === "folder";
      const pick = el("button", "btn outline");
      pick.innerHTML = iconHtml("bi-folder2-open");
      pick.title = "从目录里选" + (isFolder ? "文件夹" : "文件");
      pick.dataset.pick = isFolder ? "folder" : "file";
      pick.onclick = () => openPicker(inp.value, isFolder, (chosen) => {
        inp.value = chosen;
        inp.dispatchEvent(new Event("change", { bubbles: true }));
      });
      row.appendChild(pick);

      const b = el("button", "btn outline");
      b.innerHTML = iconHtml(isFolder ? "bi-box-arrow-up-right" : "bi-file-earmark");
      b.title = "在文件管理器里打开";
      b.onclick = async () => {
        const res = await post("/api/run", { kind: "act", id: "open_path", params: { path: inp.value } });
        if (res.error) toast({ text: res.error, tone: "fail" });
      };
      row.appendChild(b);
    }
    wrap.appendChild(row);
    st.fields[f.key] = { el: inp, type: "text" };
  }

  if (f.hint) wrap.appendChild(el("div", "field-hint", esc(f.hint)));
  // 没有 for/id 关联，但 screen reader 和自动化都靠 aria-label 认控件
  wrap.querySelectorAll("input,select,textarea").forEach((n) => {
    if (!n.getAttribute("aria-label")) n.setAttribute("aria-label", f.label);
  });
  return wrap;
}

function buildMirrorField(wrap, f, st) {
  const presets = f.presets || [];

  // 开关先行。关掉只是「暂时不用它」——地址和预设都留着，重新勾上就回来，
  // 所以不要用「值清空」来表达关闭状态，那样用户改过的东西会丢。
  let onBox = null;
  if (f.switch_key) {
    const row = el("label", "mirror-switch");
    onBox = el("input");
    onBox.type = "checkbox";
    onBox.checked = f.enabled !== false;
    row.appendChild(onBox);
    row.appendChild(el("span", "ms-label", esc(f.switch_label || "启用镜像")));
    wrap.appendChild(row);
  }

  const body = el("div", "mirror-body");
  wrap.appendChild(body);

  const isPreset = presets.some((x) => x.value === f.value);
  const sel = el("select");
  for (const o of presets) {
    const op = el("option", null, esc(o.label));
    op.value = o.value;
    sel.appendChild(op);
  }
  if (f.allow_custom !== false) {
    const op = el("option", null, esc(f.custom_label || "自定义…"));
    op.value = CUSTOM;
    sel.appendChild(op);
  }
  sel.value = isPreset ? f.value : CUSTOM;
  body.appendChild(sel);

  const customWrap = el("div", "field-row");
  const custom = el("input");
  custom.type = "text";
  custom.placeholder = f.placeholder || "https://…";
  custom.value = isPreset ? (f.custom_value || "") : (f.value || "");
  customWrap.appendChild(custom);
  body.appendChild(customWrap);

  const tools = el("div", "field-row");
  const note = el("span", "probe-note mid");
  tools.style.alignItems = "center";

  const probe = async () => {
    const value = sel.value === CUSTOM ? custom.value.trim() : sel.value;
    note.textContent = "探测中…";
    note.className = "probe-note mid";
    const res = await post("/api/run", { kind: "act", id: f.probe_action, params: { value } });
    if (res.note) {
      note.textContent = res.note;
      note.className = `probe-note ${res.note_tone || "mid"}`;
      note.title = res.note_detail || "";
    } else if (res.error) {
      note.textContent = res.error;
      note.className = "probe-note bad";
    }
  };

  if (f.probe_action) {
    const b = el("button", "btn ghost sm");
    b.innerHTML = `${iconHtml("bi-speedometer2")}测速`;
    b.onclick = probe;
    tools.appendChild(b);
  }
  if (f.auto_action) {
    const b = el("button", "btn ghost sm");
    b.innerHTML = `${iconHtml("bi-lightning-charge")}自动选最快`;
    b.onclick = async () => {
      note.textContent = "逐个探测…";
      note.className = "probe-note mid";
      const res = await post("/api/run", { kind: "act", id: f.auto_action, params: {} });
      if (res.value) {
        const hit = presets.find((x) => x.value === res.value);
        if (hit) sel.value = hit.value;
        else { sel.value = CUSTOM; custom.value = res.value; }
        toggle();
        // 服务端选完会顺手把开关打开；这里跟一下，别让 UI 显示「未启用」
        if (onBox && res.enabled !== false) { onBox.checked = true; sync(); }
        note.textContent = res.note || "已选最快";
        note.className = "probe-note ok";
        toast({ text: res.note || "已自动选择最快的源", tone: "ok" });
      } else if (res.error) {
        note.textContent = res.error;
        note.className = "probe-note bad";
      }
    };
    tools.appendChild(b);
  }
  if (f.probe_action || f.auto_action) {
    tools.appendChild(note);
    body.appendChild(tools);
  }

  const prev = el("div", "mono-preview", esc(f.preview || ""));
  body.appendChild(prev);

  const offText = el("div", "field-hint mirror-offtext", esc(f.off_text || ""));
  body.appendChild(offText);

  const isCustom = () => sel.value === CUSTOM;
  const toggle = () => { customWrap.classList.toggle("hidden", !isCustom()); };

  const sync = () => {
    const on = !onBox || onBox.checked;
    body.classList.toggle("is-off", !on);
    body.querySelectorAll("input, select, button").forEach((n) => { n.disabled = !on; });
    offText.classList.toggle("hidden", on);
    prev.classList.toggle("hidden", !on);
  };

  sel.addEventListener("change", () => { toggle(); if (isCustom()) custom.focus(); });
  custom.addEventListener("input", () => { st.fields[f.key].touched = true; });
  if (onBox) onBox.addEventListener("change", sync);
  toggle();

  st.fields[f.key] = { sel, custom, preview: prev, type: "mirror", touched: false, onBox, sync };
  sync();
}

function buildFileField(wrap, f, st) {
  // 有 target 时不再单独放一个路径框：上传完直接写进目标字段，省得两个框谁说了算
  if (!f.target) {
    const row = el("div", "field-row");
    const inp = el("input");
    inp.type = "text";
    inp.value = f.value || "";
    inp.placeholder = f.placeholder || "文件路径，或拖拽到下方";
    row.appendChild(inp);
    wrap.appendChild(row);
    st.fields[f.key] = { el: inp, type: "text" };
  } else {
    st.fields[f.key] = { type: "file" };
  }

  const zone = el("div", "dropzone");
  zone.innerHTML = `${iconHtml("bi-cloud-arrow-up")}<div>拖拽<strong>${esc(f.accept_label || "文件")}</strong>到这里，或点击选择</div>`;
  const picker = el("input");
  picker.type = "file";
  picker.className = "hidden";
  if (f.accept) picker.accept = f.accept;
  wrap.appendChild(zone);
  wrap.appendChild(picker);

  const upload = async (file) => {
    if (!file) return;
    zone.innerHTML = `${iconHtml("bi-arrow-repeat")}<div>上传 ${esc(file.name)}…</div>`;
    try {
      const r = await fetch(`/api/upload?name=${encodeURIComponent(file.name)}`, {
        method: "PUT",
        headers: { "content-type": "application/octet-stream" },
        body: file,
      });
      const d = await r.json();
      if (d.path) {
        const tgt = f.target && st.fields[f.target];
        if (tgt && tgt.el) tgt.el.value = d.path;
        zone.innerHTML = `${iconHtml("bi-check-circle")}<div>已接收 <strong>${esc(file.name)}</strong>`
          + (tgt ? "，路径已填入上方" : "") + `</div>`;
        toast({ text: `已接收 ${file.name}`, tone: "ok" });
      } else {
        zone.innerHTML = `${iconHtml("bi-x-circle")}<div>${esc(d.error || "上传失败")}</div>`;
      }
    } catch (e) {
      zone.innerHTML = `${iconHtml("bi-x-circle")}<div>上传失败：${esc(e.message)}</div>`;
    }
  };
  zone.onclick = () => picker.click();
  picker.onchange = () => upload(picker.files[0]);
  zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("over"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("over"));
  zone.addEventListener("drop", (e) => {
    e.preventDefault();
    zone.classList.remove("over");
    upload(e.dataTransfer.files[0]);
  });
}

function collect(p, st) {
  const out = {};
  for (const f of p.fields || []) {
    const h = st.fields[f.key];
    if (!h) continue;
    if (h.type === "mirror") {
      // 开关和地址一起提交。关着也照样带上地址——后端靠 <key>_on 判断用不用，
      // 这里清空地址等于把用户填过的东西删了。
      if (f.switch_key) out[f.switch_key] = !h.onBox || h.onBox.checked;
      out[f.key] = h.sel.value === CUSTOM ? h.custom.value.trim() : h.sel.value;
    } else if (h.type === "file") {
      continue;
    } else if (h.type === "bool") out[f.key] = h.el.checked;
    else if (h.type === "number") out[f.key] = h.el.value === "" ? null : Number(h.el.value);
    else out[f.key] = h.el.value;
  }
  return out;
}

/* ------------------------------------------------------------------ 按钮 */

/* 跨面板取值：按钮上写 from: ["cfg", "model"]，就把那几块表单的当前值合并进来。
   为什么需要它：配置拆成好几块（目录 / 模型 / 提示词）放在不同的导航页，
   「开始」按钮在首页。不这样取，按钮只能拿到自己那块的值，剩下的只能等用户先点保存——
   「改了没生效」的根源。
   from 写 "*" 表示所有表单——全局保存就是这么一次把整份设置发出去。 */
function collectPanels(ids) {
  const out = {};
  const list = ids || [];
  const wanted = (list === "*" || (Array.isArray(list) && list.includes("*")))
    ? formPanelIds() : list;
  for (const id of wanted) {
    const p = ((S.view && S.view.panels) || []).find((x) => x.id === id);
    const st = panelState.get(id);
    if (!p || !st || p.type !== "form") continue;
    Object.assign(out, collect(p, st));
  }
  return out;
}

/* 所有表单面板的 id。全局保存要把它们的当前值一起发出去。 */
function formPanelIds() {
  return ((S.view && S.view.panels) || [])
    .filter((x) => x && x.type === "form")
    .map((x) => x.id);
}

/* 这块表单是不是「设置表」。
   设置表才配未保存标记、才进全局保存——像「补录模型」那种临时表单，
   它的值靠表单自己的那颗按钮提交，不该把顶栏的保存按钮点亮。
   判定看两处：宿主显式标了 settings，或者表单里带一颗 save 按钮
   （form(save=True) 生成的就是它）。 */
function isSettingsPanel(p) {
  if (!p || p.type !== "form") return false;
  if (p.settings === true) return true;
  return (p.buttons || []).some((b) => b && b.save);
}

/* 所有设置表表单的 id。全局保存只发这些。 */
function settingsPanelIds() {
  return ((S.view && S.view.panels) || [])
    .filter((x) => isSettingsPanel(x))
    .map((x) => x.id);
}

/* 保存设置：把面板的当前值发给后端的 settings:save 动作。
   ids 给具体面板（存本页）或 "*"（存所有设置表）。存完把对应的「未保存」标记清掉。
   存多大范围是前端决定的——它决定发多少字段过去，后端只管把属于设置的写下去。 */
async function saveSettings(spec, ids, btn) {
  spin(btn, true);
  const isAll = ids === "*" || (Array.isArray(ids) && ids.includes("*"));
  const want = isAll ? settingsPanelIds() : ids;
  const params = collectPanels(want);
  params.scope = spec.scope || "page";
  try {
    const res = await post("/api/run", { kind: "act", id: spec.id, params });
    if (res.error) toast({ text: res.error, tone: "fail" });
    else {
      toast(res.toast || { text: "已保存", tone: "ok" });
      clearDirty(want);
    }
  } catch (e) {
    toast({ text: `保存失败：${e.message}`, tone: "fail" });
  } finally {
    spin(btn, false);
    setTimeout(loop, 80);
  }
}

function paramsFor(spec, p, st) {
  const base = spec.from && spec.from.length ? collectPanels(spec.from) : collect(p, st);
  return spec.params ? Object.assign(base, spec.params) : base;
}

function makeButton(spec, p, st) {
  const b = el("button", `btn ${spec.style || "outline"}`);
  if (spec.wide) b.classList.add("wide");
  b.innerHTML = `${iconHtml(spec.icon)}${esc(spec.label || "")}`;
  if (spec.tooltip) b.title = spec.tooltip;
  if (spec.control) {
    b.dataset.ctl = spec.control;
    b.disabled = true;
    b.onclick = () => control(spec.control);
  } else if (spec.kind === "job") {
    if (spec.needs_idle) b.dataset.needs_idle = "1";
    b.onclick = () => startJob(spec.id, paramsFor(spec, p, st), b);
  } else if (spec.save) {
    // 保存按钮：scope="page" 只存这块表单，scope="all" 把所有表单一起存。
    // 存完要把对应的「未保存」标记清掉，所以走 saveSettings 而不是 runActionButton。
    const scope = spec.scope || "page";
    b.onclick = () => saveSettings(spec, scope === "all" ? "*" : [p.id], b);
  } else {
    if (spec.needs_idle) b.dataset.needs_idle = "1";
    b.onclick = () => runActionButton(spec.id, paramsFor(spec, p, st), b);
  }
  return b;
}

function buttonRow(specs) {
  const row = el("div", "card-foot");
  for (const s of specs) {
    const b = el("button", `btn ${s.style || "outline"} sm`);
    b.innerHTML = `${iconHtml(s.icon)}${esc(s.label || "")}`;
    if (s.tooltip) b.title = s.tooltip;
    if (s.needs_idle) b.dataset.needs_idle = "1";
    if (s.save) {
      const scope = s.scope || "all";
      b.onclick = () => saveSettings(s, scope === "all" ? "*" : [], b);
    } else if (s.kind === "job") {
      // 列表面板的 actions 也可能是作业（比如「检查更新」是个 job），按 kind 分派
      b.onclick = () => startJob(s.id, s.params || {}, b);
    } else {
      b.onclick = () => runActionButton(s.id, s.params || {}, b);
    }
    row.appendChild(b);
  }
  return row;
}

function spin(btn, on) {
  if (!btn) return;
  btn.classList.toggle("spin", on);
  if (on) btn.dataset.wasOff = btn.disabled ? "1" : "";
  // wasOff 只有 "1"（原本就禁用）和 ""（原本可用）两种值。
  // 恢复时若写 !== "1"，空串会被当成 true，按钮执行一次就永久变灰。
  btn.disabled = on ? true : btn.dataset.wasOff === "1";
}

async function runActionButton(id, params, btn, spec) {
  spin(btn, true);
  try {
    const res = await post("/api/run", { kind: "act", id, params: params || {} });
    if (res.error) toast({ text: res.error, tone: "fail" });
    else if (res.toast) toast(res.toast);
    if (res.reload) location.reload();
    return res;
  } catch (e) {
    toast({ text: `调用失败：${e.message}`, tone: "fail" });
  } finally {
    spin(btn, false);
    setTimeout(loop, 80);
  }
}

async function startJob(id, params, btn) {
  spin(btn, true);
  try {
    const res = await post("/api/run", { kind: "job", id, params: params || {} });
    if (res.error) toast({ text: res.error, tone: "fail" });
    else if (res.toast) toast(res.toast);
  } catch (e) {
    toast({ text: `启动失败：${e.message}`, tone: "fail" });
  } finally {
    spin(btn, false);
    setTimeout(loop, 60);
  }
}

async function control(op, btn) {
  spin(btn, true);
  try {
    const res = await post("/api/control", { op });
    if (res.error) toast({ text: res.error, tone: "fail" });
    else if (res.toast) toast(res.toast);
  } catch (e) {
    toast({ text: `操作失败：${e.message}`, tone: "fail" });
  } finally {
    spin(btn, false);
    setTimeout(loop, 80);
  }
}

/* ------------------------------------------------------------------ 日志 */

function ensureLog() {
  if (logEl) return;
  logEl = el("div", "log");
  logEl.id = "logbox";
}

function appendLog(lines) {
  ensureLog();
  const nearBottom = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 24;
  for (const ln of lines) {
    const text = typeof ln === "string" ? ln : ln.text;
    const time = typeof ln === "string" ? "" : ln.time;
    const tone = typeof ln === "string" ? "" : (ln.tone || "");
    const line = el("div", tone ? `l-${tone}` : null);
    line.innerHTML = (time ? `<span class="l-time">${esc(time)}</span> ` : "") + esc(text);
    logEl.appendChild(line);
  }
  while (logEl.childElementCount > 800) logEl.firstElementChild.remove();
  if (nearBottom) logEl.scrollTop = logEl.scrollHeight;
}

/* ------------------------------------------------------------------ 目录选择 */

/* 浏览器拿不到本机绝对路径（安全限制），所以选目录走后端列一层、前端逐级进。
   动态建节点、不塞进 index.html：宿主只需复制 web/ 这一份，不用改页面骨架。

   这一块按「选目录时顺手要干的事」做齐了四件：
     · 路径能直接粘进去
     · 最近去过的历史能逐条删，也能全清
     · 能当场建一个新目录
     · 能当场删掉一个目录（空的确认一下就删；不空的要按名字确认） */

const PICKER_HIST_KEY = "velluwork.picker.history";
const PICKER_HIST_MAX = 12;

function pickHistory() {
  try {
    const raw = localStorage.getItem(PICKER_HIST_KEY);
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr.filter((x) => typeof x === "string" && x) : [];
  } catch (e) { return []; }
}

function pickHistorySave(list) {
  try { localStorage.setItem(PICKER_HIST_KEY, JSON.stringify(list.slice(0, PICKER_HIST_MAX))); }
  catch (e) { /* 隐私模式可能不让写 */ }
}

/* 老版本只记了「上次待过的地方」一个，搬进新的历史里 */
function pickHistorySeed() {
  if (pickHistory().length) return;
  try {
    const old = localStorage.getItem("velluwork.picker.last");
    if (old) pickHistorySave([old]);
  } catch (e) { /* 忽略 */ }
}

function pickHistoryAdd(p) {
  if (!p) return;
  pickHistorySave([p, ...pickHistory().filter((x) => x !== p)]);
}

function pickHistoryRemove(p) {
  pickHistorySave(pickHistory().filter((x) => x !== p));
}

function pickBaseName(p) {
  const parts = String(p || "").split(/[\\/]+/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

function pickSamePath(a, b) {
  const norm = (s) => String(s || "").replace(/[\\/]+$/, "").toLowerCase();
  return norm(a) === norm(b);
}

async function openPicker(initial, foldersOnly, onPick) {
  pickHistorySeed();
  let box = document.getElementById("pathPicker");
  if (box) box.remove();
  box = el("div", "picker");
  box.id = "pathPicker";
  box.innerHTML = `
    <div class="picker-card">
      <div class="picker-head">
        <i class="bi bi-folder2-open"></i>
        <span>选择${foldersOnly ? "文件夹" : "文件"}</span>
        <button type="button" class="btn ghost sm picker-act" data-new-open><i class="bi bi-folder-plus"></i>新建文件夹</button>
      </div>
      <div class="picker-new" hidden>
        <input type="text" placeholder="新文件夹的名字" aria-label="新文件夹的名字" maxlength="120" autocomplete="off">
        <button type="button" class="btn primary sm" data-new-ok>建好</button>
        <button type="button" class="btn ghost sm" data-new-cancel>取消</button>
      </div>
      <div class="picker-path">
        <input type="text" aria-label="目录路径" placeholder="也可以直接粘一个完整路径" autocomplete="off">
        <button type="button" class="btn ghost sm" data-go>转到</button>
      </div>
      <div class="picker-hist">
        <div class="picker-hist-head">
          <span>最近去过</span>
          <button type="button" class="btn ghost sm" data-hist-clear>清空</button>
        </div>
        <div class="picker-hist-list" aria-label="最近去过的目录"></div>
      </div>
      <div class="picker-list" aria-label="目录内容"></div>
      <div class="picker-foot">
        <span class="picker-current"></span>
        <button type="button" class="btn danger sm" data-del hidden>删除此目录</button>
        <button type="button" class="btn ghost sm" data-cancel>取消</button>
        <button type="button" class="btn primary sm" data-ok>选这里</button>
      </div>
      <div class="picker-confirm" hidden></div>
    </div>`;
  document.body.appendChild(box);

  const card = box.querySelector(".picker-card");
  const pathInp = box.querySelector(".picker-path input");
  const list = box.querySelector(".picker-list");
  const current = box.querySelector(".picker-current");
  const histBox = box.querySelector(".picker-hist");
  const histList = box.querySelector(".picker-hist-list");
  const newRow = box.querySelector(".picker-new");
  const newInp = newRow.querySelector("input");
  const delBtn = box.querySelector("[data-del]");
  const okBtn = box.querySelector("[data-ok]");
  const confirmBox = box.querySelector(".picker-confirm");
  let here = "";
  let parentPath = "";
  let canRemove = false;
  let removeReason = "";

  const close = () => { box.remove(); document.removeEventListener("keydown", onKey); };
  function onKey(e) { if (e.key === "Escape" && confirmBox.hidden) close(); }
  document.addEventListener("keydown", onKey);
  box.querySelector("[data-cancel]").onclick = close;
  box.onclick = (e) => { if (e.target === box) close(); };

  /* 输入框里的路径跟当前目录不一致时，主按钮改口为「转到这里」——
     免得粘完路径按「选这里」选了个不存在的目录。 */
  function syncOk() {
    const typed = pathInp.value.trim();
    okBtn.textContent = (typed && !pickSamePath(typed, here)) ? "转到这里" : "选这里";
  }

  /* ---------------------------------------------------------------- 历史 */
  function renderHistory() {
    const items = pickHistory();
    histList.innerHTML = "";
    histBox.hidden = !items.length;
    for (const p of items) {
      const row = el("div", "picker-item picker-hist-item");
      const name = el("span", "");
      name.textContent = p;
      name.title = p;
      name.onclick = () => load(p);
      row.appendChild(el("i", "bi bi-clock-history"));
      row.appendChild(name);
      const x = el("button", "picker-x");
      x.innerHTML = iconHtml("bi-x-lg");
      x.title = "从最近去过里删掉";
      x.onclick = (e) => {
        e.stopPropagation();
        pickHistoryRemove(p);
        renderHistory();
      };
      row.appendChild(x);
      histList.appendChild(row);
    }
    const clearBtn = box.querySelector("[data-hist-clear]");
    clearBtn.disabled = !items.length;
  }

  /* ---------------------------------------------------------------- 列目录 */
  async function load(path) {
    const wanted = String(path || "").trim();
    pathInp.value = wanted;
    list.textContent = "读取中…";
    try {
      const res = await post("/api/run", {
        kind: "act", id: "browse_path",
        params: { path: wanted, folders_only: foldersOnly },
      });
      if (res.error) { list.textContent = res.error; syncOk(); return; }
      const b = res.browse || {};
      here = b.path || "";
      parentPath = b.parent || "";
      canRemove = !!b.can_remove;
      removeReason = b.reason || "";
      pathInp.value = here;
      current.textContent = here;
      pickHistoryAdd(here);
      renderHistory();
      syncOk();
      delBtn.hidden = !canRemove;
      delBtn.title = canRemove ? "删掉当前这个目录" : (removeReason || "这个目录不能删");
      list.innerHTML = "";
      if (wanted && !pickSamePath(wanted, here)) {
        const note = el("div", "picker-note");
        note.innerHTML = `<i class="bi bi-info-circle"></i><span>没有这个目录，先到了 ${esc(here)}</span>`;
        list.appendChild(note);
      }
      if (b.parent) {
        const up = el("button", "picker-item");
        up.innerHTML = `<i class="bi bi-arrow-up-left"></i><span>.. 上一级</span>`;
        up.onclick = () => load(b.parent);
        list.appendChild(up);
      }
      for (const e of b.entries || []) {
        const row = el("button", "picker-item");
        row.innerHTML = `<i class="bi ${e.dir ? "bi-folder-fill" : "bi-file-earmark"}"></i><span>${esc(e.name)}</span>`;
        row.onclick = () => {
          if (e.dir) load(e.path);
          else { pathInp.value = e.path; here = e.path; syncOk(); }
        };
        list.appendChild(row);
      }
      if (!list.childElementCount) list.textContent = "这一层没有内容";
    } catch (err) {
      list.textContent = `读取失败：${err.message}`;
      syncOk();
    }
  }

  /* ---------------------------------------------------------------- 新建目录 */
  const newOpen = box.querySelector("[data-new-open]");
  const newCancel = box.querySelector("[data-new-cancel]");
  const newOk = box.querySelector("[data-new-ok]");
  newOpen.onclick = () => { newRow.hidden = false; newInp.value = ""; newInp.focus(); };
  newCancel.onclick = () => { newRow.hidden = true; newInp.value = ""; };
  newInp.onkeydown = (e) => { if (e.key === "Enter") newOk.click(); };
  newOk.onclick = async () => {
    const name = newInp.value.trim();
    if (!name) { newInp.focus(); return; }
    const res = await post("/api/run", {
      kind: "act", id: "make_dir",
      params: { parent: here || initial || "", name },
    });
    if (res.error) { toast({ text: res.error, tone: "fail" }); newInp.focus(); return; }
    newRow.hidden = true;
    newInp.value = "";
    toast({ text: `已新建 ${name}`, tone: "ok" });
    load(res.path);
  };

  /* ---------------------------------------------------------------- 删目录 */
  function showConfirm(target, items) {
    const name = pickBaseName(target);
    const needsName = items > 0;
    confirmBox.innerHTML = `
      <div class="picker-confirm-card">
        <div class="picker-confirm-title"><i class="bi bi-exclamation-triangle-fill"></i>删除目录</div>
        <div class="picker-confirm-path">${esc(target)}</div>
        <div class="picker-confirm-warn">${needsName
          ? `这个目录里有 ${items} 项，删掉就找不回来了。`
          : "这个目录是空的，删掉就行。"}</div>
        ${needsName ? `<div class="picker-confirm-row">
            <input type="text" placeholder="输入目录名 ${esc(name)} 以确认" aria-label="输入目录名以确认" autocomplete="off">
          </div>` : ""}
        <div class="picker-confirm-acts">
          <button type="button" class="btn ghost sm" data-confirm-cancel>取消</button>
          <button type="button" class="btn danger sm" data-confirm-ok${needsName ? " disabled" : ""}>删除</button>
        </div>`;
    confirmBox.hidden = false;
    const ok = confirmBox.querySelector("[data-confirm-ok]");
    const inp = confirmBox.querySelector("input");
    confirmBox.querySelector("[data-confirm-cancel]").onclick = () => { confirmBox.hidden = true; };
    if (needsName && inp) {
      inp.focus();
      inp.oninput = () => { ok.disabled = inp.value.trim() !== name; };
      inp.onkeydown = (e) => { if (e.key === "Enter" && !ok.disabled) ok.click(); };
    }
    ok.onclick = async () => {
      ok.disabled = true;
      const res = await post("/api/run", {
        kind: "act", id: "remove_dir",
        params: { path: target, recursive: true },
      });
      if (res.error) {
        toast({ text: res.error, tone: "fail" });
        confirmBox.hidden = true;
        return;
      }
      confirmBox.hidden = true;
      toast({ text: "目录已删除", tone: "ok" });
      load(parentPath || "");
    };
  }

  delBtn.onclick = async () => {
    if (!here) return;
    const probe = await post("/api/run", {
      kind: "act", id: "remove_dir",
      params: { path: here, dry_run: true },
    });
    if (probe.error) { toast({ text: probe.error, tone: "fail" }); return; }
    showConfirm(here, probe.items || 0);
  };

  /* ---------------------------------------------------------------- 收尾 */
  box.querySelector("[data-go]").onclick = () => load(pathInp.value.trim());
  pathInp.onkeydown = (e) => { if (e.key === "Enter") load(pathInp.value.trim()); };
  pathInp.oninput = syncOk;
  box.querySelector("[data-hist-clear]").onclick = () => {
    pickHistorySave([]);
    renderHistory();
  };
  okBtn.onclick = () => {
    const typed = pathInp.value.trim();
    if (typed && !pickSamePath(typed, here)) { load(typed); return; }
    const chosen = here || typed;
    if (!chosen) return;
    pickHistoryAdd(chosen);
    onPick(chosen);
    close();
  };
  load(initial || "");
}

/* ------------------------------------------------------------------ 启动 */

bootEl = document.getElementById("boot");
contentEl = document.getElementById("content");
navEl = document.getElementById("nav");
topEl = document.getElementById("topbar");
sideEl = document.getElementById("sidebar");
scrimEl = document.getElementById("navScrim");
footEl = document.getElementById("sideFoot");

if (scrimEl) scrimEl.onclick = closeDrawer;
const closeBtn = document.getElementById("navClose");
if (closeBtn) closeBtn.onclick = closeDrawer;
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeDrawer();
});

// 作业控制条的按钮：事件委托，内容区重绘也不用重新挂
contentEl.addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-jobbar]");
  if (!b || b.disabled) return;
  const kind = b.dataset.jobbar;
  const spec = (S.view && S.view.jobbar) || {};
  if (kind === "start") {
    const start = spec.start || {};
    if (!start.id) return;
    startJob(start.id, collectPanels(start.from || []), b);
  } else if (kind === "cancel") {
    control("cancel", b);
  } else if (kind === "hard") {
    control("hard", b);
  }
});

setInterval(tickElapsed, 1000);
loop();
