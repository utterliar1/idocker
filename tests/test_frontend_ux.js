/* ============================================================
   前端「使用者体验」回归测试
   ------------------------------------------------------------
   零依赖：手写 DOM 桩 + vm 直接跑 webapp/app/static/app.js。
   覆盖本轮为「打开就知道该不该更新」做的改动：

     · 概览条四种状态（未检测 / 有可更新 / 全部最新 / 检测中）
     · 可更新的容器置顶 + 行高亮 + 按钮变主色
     · 一键更新 / 单个更新前必须先确认，取消则不发请求
     · 打开页面自动检测（过期才跑、不弹执行面板、不重复触发）
     · ?autocheck=0 能彻底关掉自动检测
     · 轻提示 toast 收到结果文案

   与 test_frontend.js 分开是为了各管一摊：那边盯自动刷新的时序，
   这边盯交互与状态呈现，改坏哪块一眼能看出是哪边。

   跑法：  node tests/test_frontend_ux.js
   ============================================================ */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const APP = path.join(__dirname, "..", "webapp", "app", "static", "app.js");
const SRC = fs.readFileSync(APP, "utf8");

let PASS = 0, FAIL = 0;
function ok(name, cond, extra) {
  if (cond) { PASS++; console.log("  \u2713 " + name); }
  else {
    FAIL++;
    console.log("  \u2717 " + name + (extra !== undefined ? "  \u2192 " + JSON.stringify(extra) : ""));
  }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* ---------------- DOM 桩（比基础版多记 childNodes，才能断言 toast） ---------------- */
function makeEl(id) {
  const el = {
    id, textContent: "", value: "", checked: false, disabled: false,
    title: "", scrollTop: 0, className: "", style: {}, dataset: {},
    childNodes: [], _listeners: {}, _htmlWrites: [],
    classList: {
      _s: {},
      add(c) { this._s[c] = 1; },
      remove(c) { delete this._s[c]; },
      contains(c) { return !!this._s[c]; },
      toggle(c, on) {
        if (on === undefined) { this._s[c] ? delete this._s[c] : (this._s[c] = 1); }
        else if (on) { this._s[c] = 1; } else { delete this._s[c]; }
      }
    },
    addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    getAttribute() { return null; },
    setAttribute() {},
    querySelectorAll() { return []; },
    appendChild(c) { this.childNodes.push(c); return c; },
    removeChild(c) {
      const i = this.childNodes.indexOf(c);
      if (i >= 0) this.childNodes.splice(i, 1);
      return c;
    },
    focus() {},
    click() { (this._listeners.click || []).forEach((fn) => fn.call(this, { target: this })); }
  };
  let html = "";
  Object.defineProperty(el, "innerHTML", {
    get() { return html; },
    set(v) { html = String(v); el._htmlWrites.push(html); }
  });
  return el;
}

const CONTAINERS = [
  { name: "clash", repo: "metacubex/mihomo", tag: "latest",
    state: "running", status: "Up 3 days (healthy)", id: "9f2a1c0b7d33",
    ipaddr: "192.168.3.4", local_pulled: "09-20 10:00" },
  { name: "lucky", repo: "gdy666/lucky", tag: "2.27.2",
    state: "running", status: "Up 2 days (healthy)", id: "1a2b3c4d5e6f",
    ipaddr: "192.168.3.5", local_pulled: "09-25 08:11" },
  { name: "adguard", repo: "adguard/adguardhome", tag: "latest",
    state: "running", status: "Up 6 hours", id: "77aa88bb99cc",
    ipaddr: "192.168.3.6", local_pulled: "09-19 22:40" }
];

// 两个有新版本（clash / adguard）、一个已最新（lucky）
const CHECKED = {
  checked_at: Math.floor(Date.now() / 1000) - 60,
  at_str: "2026-09-26 19:50:00",
  items: {
    "metacubex/mihomo:latest": { status: "newer" },
    "gdy666/lucky:2.27.2": { status: "latest" },
    "adguard/adguardhome:latest": { status: "newer" }
  }
};

/* ---------------- 建一个独立的运行环境 ---------------- */
function boot(opts) {
  opts = opts || {};
  const els = {}, docHandlers = {}, fetches = [], sources = [];
  let toggles = [];
  const documentStub = {
    getElementById(id) { return els[id] || (els[id] = makeEl(id)); },
    createElement(tag) { return makeEl("<" + tag + ">"); },
    querySelectorAll(sel) {
      if (sel !== ".ct-check-toggle") return [];
      const html = (els.ctBody && els.ctBody.innerHTML) || "";
      toggles = [];
      const re = /ct-check-toggle" data-name="([^"]+)"( checked)?/g;
      let m;
      while ((m = re.exec(html))) {
        const el = makeEl("toggle-" + m[1]);
        el.dataset.name = m[1];
        el.checked = !!m[2];
        toggles.push(el);
      }
      return toggles;
    },
    addEventListener(t, fn) { (docHandlers[t] = docHandlers[t] || []).push(fn); },
    hidden: false
  };
  function overviewPayload() {
    return {
      ok: true,
      data: {
        containers: CONTAINERS,
        images_count: 9,
        config: {
          router_url: "192.168.3.1", username: "admin", password_set: true,
          version: "1.4.0", registries: ["https://docker.1ms.run"], dry_run: false,
          auth_enabled: true
        },
        server: { overview: { docker_version: "28.3.3", status: 1 } },
        check: opts.check === undefined ? CHECKED : opts.check,
        history: [],
        settings: { pull_timeout: 900, schedules: [], check_exclude: opts.checkExclude || [] },
        mirrors: ["https://docker.1ms.run"],
        alerts: opts.alerts || { intents: [], ipam: [], reconcile: [] }
      }
    };
  }
  function fetchStub(url, init) {
    fetches.push({ url, method: (init && init.method) || "GET",
                   body: init && init.body ? JSON.parse(init.body) : null });
    let payload;
    if (url.indexOf("/api/overview") === 0) payload = overviewPayload();
    else if (url.indexOf("/api/check") === 0) payload = { ok: true, job_id: "job-check" };
    else if (url.indexOf("/api/update") === 0) payload = { ok: true, job_id: "job-update" };
    else if (url.indexOf("/api/images/search") === 0) {
      payload = { ok: true, data: opts.imageSearch || { page: 1, total: 0, list: [] } };
    }
    else if (url.indexOf("/api/settings") === 0) {
      const ce = init && init.body ? JSON.parse(init.body).check_exclude : null;
      let list = (opts.checkExclude || []).slice();
      if (ce && ce.name) {
        list = ce.excluded ? list.concat([ce.name]) : list.filter((n) => n !== ce.name);
      }
      payload = { ok: true, data: { pull_timeout: 900, schedules: [], check_exclude: list } };
    }
    else if (url.indexOf("/api/history") === 0) payload = { ok: true, data: [] };
    else payload = { ok: true, data: [] };
    return Promise.resolve({
      ok: true, status: 200,
      json: () => Promise.resolve(payload)
    });
  }
  const ls = {
    _d: {},
    getItem(k) { return k in this._d ? this._d[k] : null; },
    setItem(k, v) { this._d[k] = String(v); }
  };
  function FakeEventSource(url) {
    this.url = url; this.readyState = 0; this._h = {};
    this.addEventListener = (t, f) => { (this._h[t] = this._h[t] || []).push(f); };
    this.close = () => { this.readyState = 2; };
    sources.push(this);
  }
  FakeEventSource.prototype.emit = function (t, obj) {
    (this._h[t] || []).forEach((f) => f({ data: JSON.stringify(obj) }));
  };
  FakeEventSource.prototype.emitRaw = function (t, raw) {
    (this._h[t] || []).forEach((f) => f({ data: raw }));
  };

  const ctx = {
    document: documentStub,
    location: { search: opts.search || "?autorefresh=5" },
    localStorage: ls,
    fetch: fetchStub,
    EventSource: FakeEventSource,
    navigator: {},
    console,
    alert() {},
    setTimeout, clearTimeout, setInterval, clearInterval,
    Promise, JSON, Date, Math, Set, Object, Array, String, Number,
    parseInt, parseFloat, isNaN
  };
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(SRC, ctx, { filename: "app.js" });
  return {
    els, fetches, sources, docHandlers, ls,
    toggles: () => toggles,
    el: (id) => els[id] || (els[id] = makeEl(id)),
    calls: (prefix) => fetches.filter((f) => f.url.indexOf(prefix) === 0),
    lastHtml: (id) => {
      const w = (els[id] || {})._htmlWrites || [];
      return w.length ? w[w.length - 1] : "";
    }
  };
}

(async function main() {
  /* ============================================================ */
  console.log("\n=== A. 还没检测过：不谎报「最新」，给出检测入口 ===");
  {
    const app = boot({ check: {} });
    await sleep(150);
    ok("概览条提示尚未检测",
       /尚未检测上游版本/.test(app.el("updStat").textContent), app.el("updStat").textContent);
    ok("没有可更新项时不显示「一键更新」按钮",
       app.el("btnUpdateAll").classList.contains("hidden"));
    ok("概览条有「检测版本」按钮且可用", app.el("btnCheckInline").disabled === false);
  }

  /* ============================================================ */
  console.log("\n=== B. 检测过：一眼看到有几个要更新 ===");
  let B;
  {
    B = boot({});
    await sleep(150);
    const stat = B.el("updStat").textContent;
    ok("概览条报出可更新数量", /有 2 个容器可以更新/.test(stat), stat);
    ok("按钮文案带上数量", B.el("btnUpdateAll").textContent === "更新这 2 个",
       B.el("btnUpdateAll").textContent);
    ok("有可更新项时按钮不再隐藏",
       !B.el("btnUpdateAll").classList.contains("hidden"));
    ok("概览条状态用醒目的 newer 样式",
       B.el("updStat").className === "upd-stat newer", B.el("updStat").className);

    const html = B.lastHtml("ctBody");
    ok("可更新的行加了 need-upd 高亮",
       (html.match(/class="need-upd"/g) || []).length === 2,
       (html.match(/class="need-upd"/g) || []).length);
    ok("可更新的行排在已最新的前面",
       html.indexOf("adguard") < html.indexOf("lucky") &&
       html.indexOf("clash") < html.indexOf("lucky"));
    ok("可更新那行的「更新」按钮变主色",
       /btn tiny primary ct-upd" data-name="adguard"/.test(html), html.slice(0, 400));
    ok("已最新的行按钮保持普通样式",
       /btn tiny ct-upd" data-name="lucky"/.test(html));
  }

  /* ============================================================ */
  console.log("\n=== C. 一键更新：先确认，再执行 ===");
  {
    const before = B.calls("/api/update").length;
    B.el("btnUpdateAll").click();
    await sleep(60);
    ok("点「一键更新」先弹确认框，没有直接开跑",
       !B.el("cfmModal").classList.contains("hidden") &&
       B.calls("/api/update").length === before);
    const body = B.el("cfmBody").innerHTML;
    ok("确认框列出了要更新的容器", body.indexOf("adguard") >= 0 && body.indexOf("clash") >= 0);
    ok("确认框说明了会重启、服务会短暂中断",
       /重启一次/.test(body) && /中断/.test(body), body);
    ok("确认按钮是危险色（提醒这不是只读操作）",
       B.el("cfmOk").className === "btn danger", B.el("cfmOk").className);

    B.el("cfmCancel").click();
    await sleep(60);
    ok("点「取消」不发更新请求", B.calls("/api/update").length === before);
    ok("点「取消」关掉确认框", B.el("cfmModal").classList.contains("hidden"));

    B.el("btnUpdateAll").click();
    await sleep(60);
    B.el("cfmOk").click();
    await sleep(120);
    const calls = B.calls("/api/update");
    ok("点「开始更新」才真的发请求", calls.length === before + 1);
    ok("请求里带的正是那两个可更新容器",
       calls.length && calls[calls.length - 1].body.containers.join(",") === "adguard,clash",
       calls.length && calls[calls.length - 1].body);
    ok("更新任务连上了事件流",
       B.sources.some((s) => s.url.indexOf("job-update") > 0));
  }

  /* ============================================================ */
  console.log("\n=== D. 打开页面自动检测（结果过期时） ===");
  {
    const app = boot({ check: {}, search: "?autorefresh=5&autocheck=60" });
    await sleep(200);
    ok("刚打开还没急着检测", app.calls("/api/check").length === 0);
    await sleep(1000);
    ok("过一会儿自动发起了版本检测", app.calls("/api/check").length === 1,
       app.calls("/api/check").length);
    ok("自动检测走的是静默模式：完全不碰执行面板",
       app.el("execTitle").textContent === "" && app.el("log").innerHTML === "",
       { title: app.el("execTitle").textContent, log: app.el("log").innerHTML });
    ok("但概览条会显示「正在检测」",
       /正在检测上游版本/.test(app.el("updStat").textContent), app.el("updStat").textContent);
    ok("检测期间按钮变「检测中…」且禁用",
       app.el("btnCheck").textContent === "检测中…" && app.el("btnCheck").disabled === true);
    ok("检测期间不会重复发起",
       app.calls("/api/check").length === 1);

    // 模拟检测结果回来
    const es = app.sources[app.sources.length - 1];
    es.emitRaw("snapshot", JSON.stringify({ id: "job-check", kind: "check", targets: [] }));
    es.emit("check_result", { results: [
      { image: "metacubex/mihomo:latest", container: "clash", status: "newer" },
      { image: "gdy666/lucky:2.27.2", container: "lucky", status: "latest" },
      { image: "adguard/adguardhome:latest", container: "adguard", status: "latest" }
    ]});
    es.emit("done", { ok: true, message: "已检查 3 个镜像" });
    await sleep(200);

    ok("检测完成后按钮恢复", app.el("btnCheck").textContent === "检查更新" &&
       app.el("btnCheck").disabled === false, app.el("btnCheck").textContent);
    ok("概览条按最新结果更新为「有 1 个」",
       /有 1 个容器可以更新/.test(app.el("updStat").textContent), app.el("updStat").textContent);
    ok("轻提示告诉用户检测结果",
       app.el("toastWrap").childNodes.length > 0 &&
       /版本检测完成/.test(app.el("toastWrap").childNodes[0].textContent),
       app.el("toastWrap").childNodes.map((n) => n.textContent));
  }

  /* ============================================================ */
  console.log("\n=== E. ?autocheck=0 能彻底关掉自动检测 ===");
  {
    const app = boot({ check: {}, search: "?autorefresh=5&autocheck=0" });
    await sleep(1400);
    ok("关闭后不会自动检测", app.calls("/api/check").length === 0,
       app.calls("/api/check").length);
    app.el("btnCheckInline").click();
    await sleep(200);
    ok("手动点「检测版本」仍然可用", app.calls("/api/check").length === 1);
    ok("手动检测会打开执行面板（对照：自动检测不会）",
       app.el("execTitle").textContent === "正在检测上游版本",
       app.el("execTitle").textContent);
  }

  /* ============================================================ */
  console.log("\n=== F. 全部最新时的结论 ===");
  {
    const allLatest = {
      checked_at: Math.floor(Date.now() / 1000) - 30,
      at_str: "2026-09-26 19:55:00",
      items: {
        "metacubex/mihomo:latest": { status: "latest" },
        "gdy666/lucky:2.27.2": { status: "latest" },
        "adguard/adguardhome:latest": { status: "latest" }
      }
    };
    const app = boot({ check: allLatest, search: "?autorefresh=5&autocheck=0" });
    await sleep(150);
    ok("全部最新时给出肯定结论",
       /全部 3 个容器都已是最新/.test(app.el("updStat").textContent),
       app.el("updStat").textContent);
    ok("全部最新时用 ok 样式", app.el("updStat").className === "upd-stat ok",
       app.el("updStat").className);
    ok("全部最新时不显示一键更新",
       app.el("btnUpdateAll").classList.contains("hidden"));
  }

  /* ============================================================ */
  console.log("\n=== G. 查询失败时如实说明 ===");
  {
    const someFailed = {
      checked_at: Math.floor(Date.now() / 1000) - 30,
      at_str: "2026-09-26 19:55:00",
      items: {
        "metacubex/mihomo:latest": { status: "newer" },
        "gdy666/lucky:2.27.2": { status: "failed" },
        "adguard/adguardhome:latest": { status: "latest" }
      }
    };
    const app = boot({ check: someFailed, search: "?autorefresh=5&autocheck=0" });
    await sleep(150);
    ok("部分查询失败时同时报出两个数字",
       /有 1 个容器可以更新/.test(app.el("updStat").textContent) &&
       /1 个查询失败/.test(app.el("updStat").textContent),
       app.el("updStat").textContent);
  }

  /* ============================================================ */
  console.log("\n=== H. 容器消失后选中态不残留（不对幽灵容器发请求）===");
  {
    const app = boot({ search: "?autorefresh=5&autocheck=0" });
    await sleep(150);
    app.el("checkAll").checked = true;
    app.el("checkAll")._listeners.change.forEach((fn) => fn.call(app.el("checkAll")));
    await sleep(50);
    ok("全选后显示 3 个选中",
       app.el("btnUpdateSelected").textContent === "更新选中 (3)",
       app.el("btnUpdateSelected").textContent);

    // 模拟 clash 被删掉，然后手动刷新总览
    const idx = CONTAINERS.findIndex((c) => c.name === "clash");
    const removed = CONTAINERS.splice(idx, 1)[0];
    app.el("btnRefresh").click();
    await sleep(200);
    ok("容器消失后选中数自动收缩为 2（残留键被清掉）",
       app.el("btnUpdateSelected").textContent === "更新选中 (2)",
       app.el("btnUpdateSelected").textContent);

    const before = app.calls("/api/update").length;
    app.el("btnUpdateSelected").click();
    await sleep(50);
    app.el("cfmOk").click();
    await sleep(120);
    const calls = app.calls("/api/update");
    ok("更新请求只含仍存在的容器，不含已删除的 clash",
       calls.length === before + 1 &&
       calls[calls.length - 1].body.containers.indexOf("clash") < 0,
       calls.length && calls[calls.length - 1].body);
    CONTAINERS.splice(idx, 0, removed);      // 还原，避免影响其他用例
  }

  /* ============================================================ */
  console.log("\n=== I. 锁定在固定版本 tag：不再谎报「全部最新」，可一键切到 latest ===");
  {
    // lucky 挂 gdy666/lucky:2.27.2（纯版本号）→ 后端会标 pinned=ahead。
    // 旧版这种情况下只会显示「✓ 全部 3 个容器都已是最新」，用户便以为没新版 ——
    // 实测踩过（vaultwarden 锁 1.37.3，latest 已是 1.37.4）。
    const pinnedCheck = {
      checked_at: Math.floor(Date.now() / 1000) - 60,
      at_str: "2026-10-16 16:00:00",
      items: {
        "metacubex/mihomo:latest": { status: "latest" },
        "gdy666/lucky:2.27.2": { status: "latest", pinned: "ahead" },
        "adguard/adguardhome:latest": { status: "latest" }
      }
    };
    const app = boot({ check: pinnedCheck, search: "?autorefresh=5&autocheck=0" });
    await sleep(150);

    const stat = app.el("updStat").textContent;
    ok("不再谎报「全部最新」，单独交代锁定容器",
       /锁定在固定版本/.test(stat) && !/都已是最新/.test(stat), stat);
    ok("概览条用 pinned 专属样式（与 ok / newer 区分）",
       app.el("updStat").className === "upd-stat pinned", app.el("updStat").className);
    ok("给出「切到 latest」按钮且写明数量",
       !app.el("btnPinToLatest").classList.contains("hidden") &&
       /1 个/.test(app.el("btnPinToLatest").textContent),
       app.el("btnPinToLatest").textContent);
    ok("此时没有「可更新」，所以不显示一键更新",
       app.el("btnUpdateAll").classList.contains("hidden"));

    const html = app.lastHtml("ctBody");
    ok("锁定行标出「⚑ 锁定」",
       /badge pin/.test(html) && html.indexOf("⚑ 锁定") >= 0);
    ok("锁定行有专属行标记 row-pinned", /class="row-pinned"/.test(html));
    ok("锁定行给了行内「切到 latest」按钮",
       /ct-pin" data-name="lucky"/.test(html), html.slice(0, 800));
    ok("只有锁定那一行有标记（跟随 latest 的两行没有）",
       (html.match(/badge pin/g) || []).length === 1,
       (html.match(/badge pin/g) || []).length);

    // 点概览条「切到 latest」→ 先确认；确认框必须讲清语义是「不再锁定」而非「固定到 latest」
    const before = app.calls("/api/update").length;
    app.el("btnPinToLatest").click();
    await sleep(60);
    ok("点「切到 latest」先弹确认框，没有直接开跑",
       !app.el("cfmModal").classList.contains("hidden") &&
       app.calls("/api/update").length === before);
    const body = app.el("cfmBody").innerHTML;
    ok("确认框说明是「切换为跟随 latest」而不是「固定为 latest」",
       /切换为跟随 latest/.test(body) && !/版本固定为/.test(body), body);
    ok("确认框点出它当前锁在哪个版本", /锁定在 2\.27\.2/.test(body), body);
    ok("确认按钮文案是「切到 latest」",
       app.el("cfmOk").textContent === "切到 latest", app.el("cfmOk").textContent);

    app.el("cfmOk").click();
    await sleep(120);
    const calls = app.calls("/api/update");
    ok("确认后才真的发请求", calls.length === before + 1);
    ok("请求带上 tag=latest", calls.length && calls[calls.length - 1].body.tag === "latest",
       calls.length && calls[calls.length - 1].body);
    ok("请求只针对锁定的那个容器",
       calls.length && calls[calls.length - 1].body.containers.join(",") === "lucky",
       calls.length && calls[calls.length - 1].body);

    // 对照：锁定解除后，回到「全部最新」的正常呈现，且不再显示切换入口
    const cleared = {
      checked_at: Math.floor(Date.now() / 1000) - 30,
      at_str: "2026-10-16 16:10:00",
      items: {
        "metacubex/mihomo:latest": { status: "latest" },
        "gdy666/lucky:2.27.2": { status: "latest" },
        "adguard/adguardhome:latest": { status: "latest" }
      }
    };
    const app2 = boot({ check: cleared, search: "?autorefresh=5&autocheck=0" });
    await sleep(150);
    ok("锁定解除后恢复「都已是最新」的肯定结论",
       /都已是最新/.test(app2.el("updStat").textContent) &&
       app2.el("updStat").className === "upd-stat ok",
       app2.el("updStat").textContent);
    ok("没有锁定容器时不显示「切到 latest」按钮",
       app2.el("btnPinToLatest").classList.contains("hidden"));
  }

  /* ============================================================ */
  console.log("\n=== G. 第一批：前端转义残留 + 抓包脱敏 ===");
  {
    const payload = '"><svg onload=alert(1)>';
    const app = boot({
      search: "?autorefresh=5&autocheck=0",
      imageSearch: { page: 1, total: payload, list: [{
        namespace: "evil", name: "img", description: "d",
        star_count: payload, pull_count: payload, is_official: false }] }
    });
    await sleep(150);
    app.el("imgSearch").value = "img";
    app.el("btnImgSearch").click();
    await sleep(80);
    const html = app.lastHtml("imgSearchResult");
    ok("镜像搜索计数转义（total/star/pull 不注入标签）",
       html.indexOf("<svg onload") < 0 && html.indexOf("&lt;svg") >= 0,
       html.slice(0, 400));
    ok("repo 不拼进 querySelector 选择器",
       SRC.indexOf("'.si-tag[data-repo=\"") < 0 && SRC.indexOf('querySelectorAll(".si-tag")') >= 0);

    // renderFlow：snapshot 里的 step.state 异常值白名单化
    app.el("btnCheck").click();
    await sleep(80);
    const es = app.sources[app.sources.length - 1];
    es.emitRaw("snapshot", JSON.stringify({
      id: "job-check", kind: "check", targets: [],
      steps: [{ key: "login", name: "登录", desc: "", state: payload, message: "" }]
    }));
    await sleep(30);
    const flow = app.lastHtml("flow");
    ok("流程 step.state 白名单化（不注入 class 属性）",
       flow.indexOf("<svg onload") < 0 && flow.indexOf('class="step pending"') >= 0,
       flow.slice(0, 300));
    ok("历史日志 level 白名单化",
       SRC.indexOf('["plain", "debug", "error", "warn", "info", "ok"]') >= 0);
  }
  {
    // capture-ikuai-api.js：记录/导出前脱敏（登录 pass 可逆，绝不能落明文）
    const capSrc = fs.readFileSync(
      path.join(__dirname, "..", "tools", "capture-ikuai-api.js"), "utf8");
    const logs = [];
    const capCtx = {
      console: { log: (...a) => logs.push(a.join(" ")), warn() {} },
      location: { href: "https://router.example/" },
      document: {
        createElement: () => ({ click() {} }),
        body: { appendChild() {}, removeChild() {} }
      },
      Blob: class { constructor(parts) { this.parts = parts; } },
      URL: { createObjectURL: () => "blob:fake" },
      Headers: class {},
      XMLHttpRequest: class {}
    };
    capCtx.window = capCtx;
    capCtx.fetch = () => Promise.resolve({});
    vm.createContext(capCtx);
    vm.runInContext(capSrc, capCtx, { filename: "capture-ikuai-api.js" });
    capCtx.fetch("/Action/login", {
      method: "POST",
      headers: { Authorization: "Basic c2VjcmV0", "Content-Type": "application/json" },
      body: JSON.stringify({ username: "admin", passwd: "md5secret",
                             pass: "c2FsdF9wbGFpbnNlY3JldA==",
                             nested: { token: "tok-secret" } })
    });
    const dump = capCtx.__IKUAI_CAP__.dump();
    ok("抓包导出不含明文/可逆凭据",
       dump.indexOf("md5secret") < 0 && dump.indexOf("c2FsdF9wbGFpbnNlY3JldA==") < 0
       && dump.indexOf("tok-secret") < 0 && dump.indexOf("c2VjcmV0") < 0,
       dump.slice(0, 400));
    ok("抓包导出保留结构且打码为 ***",
       dump.indexOf("passwd") >= 0 && dump.indexOf("***") >= 0
       && dump.indexOf("admin") >= 0,
       dump.slice(0, 400));
    ok("抓包控制台打印也不泄漏凭据",
       logs.join("\n").indexOf("md5secret") < 0
       && logs.join("\n").indexOf("c2FsdF9wbGFpbnNlY3JldA==") < 0);
  }


  /* ============================================================ */
  console.log("\n=== H. 检测豁免名单：已跳过徽标 / 计数 / 开关 / autocheck 标记 ===");
  {
    // 窄屏防回归：开关轨道不得被 flex 压缩，否则开状态圆钮溢出压住文字
    // （iOS Safari 实机截图复现）。这是 CSS 文本断言，防的是关键规则被删改，
    // 不能替代真机渲染检查。
    const css = fs.readFileSync(
      path.join(__dirname, "..", "webapp", "app", "static", "style.css"), "utf8");
    ok("mini-switch 不被 flex 压缩",
       /\.mini-switch\s*\{[^}]*flex:\s*0 0 auto/.test(css));
    ok("自动检测文字不被压缩",
       /\.ct-autocheck > span\s*\{[^}]*flex:\s*0 0 auto/.test(css));
    // 纵向对齐防回归：mini-switch 必须与顶部「演练」开关同一结构
    // （隐藏 input + span.switch-track，圆钮是轨道 ::after）。
    // 拿 checkbox 本身当轨道时 iOS Safari 伪元素定位不可靠，
    // 圆钮会纵向偏离轨道中心（实机截图复现）。
    const appJs = fs.readFileSync(
      path.join(__dirname, "..", "webapp", "app", "static", "app.js"), "utf8");
    ok("mini-switch input 隐藏、轨道走 switch-track",
       /\.mini-switch input\s*\{[^}]*display:\s*none/.test(css)
       && /\.switch-track\s*\{[^}]*flex:\s*0 0 32px[^}]*height:\s*18px/.test(css)
       && /\.switch-track::after\s*\{[^}]*top:\s*2px[^}]*width:\s*14px[^}]*height:\s*14px/.test(css)
       && /\.mini-switch input:checked \+ \.switch-track::after/.test(css));
    ok("不再拿 checkbox 本身当轨道",
       !/\.mini-switch input::after/.test(css)
       && !/\.mini-switch input\s*\{[^}]*appearance/.test(css));
    ok("容器行与定时任务开关都带 switch-track 轨道",
       /ct-check-toggle[\s\S]{0,160}?><span class="switch-track"><\/span>/.test(appJs)
       && /sc-toggle[\s\S]{0,160}?><span class="switch-track"><\/span>/.test(appJs));
  }
  {
    // clash、adguard 本来有新版，豁免 clash 后只剩 adguard 算可更新
    const app = boot({ search: "?autorefresh=5&autocheck=0", checkExclude: ["clash"] });
    await sleep(150);
    const html = app.lastHtml("ctBody");
    ok("豁免容器显示「已跳过」徽标", /badge gray[^>]*>已跳过/.test(html), html.slice(0, 600));
    ok("每行有自动检测开关", (html.match(/ct-check-toggle/g) || []).length === 3);
    ok("豁免行开关为关、其余为开",
       /ct-check-toggle" data-name="clash">/.test(html)
       && /ct-check-toggle" data-name="lucky" checked>/.test(html), html.slice(0, 800));
    const stat = app.el("updStat").textContent;
    ok("概览只算未豁免的可更新数", /有 1 个容器可以更新/.test(stat), stat);
    ok("一键更新只更新未豁免的", app.el("btnUpdateAll").textContent === "更新这 1 个",
       app.el("btnUpdateAll").textContent);
  }
  {
    // 全部最新 + 一个豁免：不谎报全部最新，也不算未确认
    const allLatest = {
      checked_at: Math.floor(Date.now() / 1000) - 60, at_str: "2026-09-26 19:50:00",
      items: {
        "metacubex/mihomo:latest": { status: "unknown" },
        "gdy666/lucky:2.27.2": { status: "latest" },
        "adguard/adguardhome:latest": { status: "latest" }
      }
    };
    const app = boot({ search: "?autorefresh=5&autocheck=0",
                       check: allLatest, checkExclude: ["clash"] });
    await sleep(150);
    const stat = app.el("updStat").textContent;
    ok("豁免不计入未确认、结论交代跳过数",
       /检测的 2 个容器都已是最新（另 1 个已跳过自动检测）/.test(stat), stat);
  }
  {
    // 开关切换即时保存到 /api/settings
    const app = boot({ search: "?autorefresh=5&autocheck=0" });
    await sleep(150);
    const t = app.toggles().filter((x) => x.dataset.name === "clash")[0];
    ok("能找到 clash 的自动检测开关", !!t);
    if (t) {
      t.checked = false;
      (t._listeners.change || []).forEach((fn) => fn.call(t, { target: t }));
    }
    await sleep(80);
    const posts = app.calls("/api/settings");
    ok("关开关即时保存豁免",
       posts.length === 1 && posts[0].body.check_exclude.name === "clash"
       && posts[0].body.check_exclude.excluded === true, posts);
    ok("保存后界面显示已跳过", /已跳过/.test(app.lastHtml("ctBody")));
  }
  {
    // 页面 autocheck 带 auto:true，手动点击不带
    const stale = { checked_at: 1, at_str: "2026-09-20 10:00:00", items: {} };
    const app = boot({ check: stale });
    await sleep(1200);
    const autoCalls = app.calls("/api/check");
    ok("页面自动检测带 auto 标记",
       autoCalls.length >= 1 && autoCalls[0].body.auto === true, autoCalls);
  }


  /* ============================================================ */
  console.log("\n=== J. 第三批：stuck 提示切回 + 意图/IPAM alerts 横幅 ===");
  {
    const stuckCheck = {
      checked_at: Math.floor(Date.now() / 1000) - 60,
      at_str: "2026-10-16 16:00:00",
      items: {
        "metacubex/mihomo:latest": { status: "latest" },
        "gdy666/lucky:2.27.2": { status: "latest", pinned: "stuck" },
        "adguard/adguardhome:latest": { status: "latest" }
      }
    };
    const app = boot({
      check: stuckCheck, search: "?autorefresh=5&autocheck=0",
      alerts: {
        reconcile: ["对账：lucky 停在 2.27.2，请切回 latest"],
        intents: [{ id: "j1:lucky", container: "lucky", from_tag: "latest",
                    to_tag: "latest", stage: "attention:hoist-on-version-tag",
                    note: "停在 <b>2.27.2</b>" }],
        ipam: [{ id: "m1", container: "clash", kind: "disappeared",
                 ip: "192.168.3.4", count: 2, context: "消失后重建" }]
      }
    });
    await sleep(150);
    const stat = app.el("updStat").textContent;
    ok("stuck 不谎报全部最新，给出切到 latest",
       /锁定在固定版本/.test(stat) && !/都已是最新/.test(stat)
       && !app.el("btnPinToLatest").classList.contains("hidden"), stat);
    ok("stuck 行有锁定标记与行内切回按钮",
       /badge pin/.test(app.lastHtml("ctBody"))
       && /ct-pin" data-name="lucky"/.test(app.lastHtml("ctBody")));
    const banner = app.el("alertBanner");
    ok("alerts 横幅显示对账/意图/IPAM 三类提示",
       !banner.classList.contains("hidden")
       && /对账：lucky/.test(banner.innerHTML)
       && /未完成意图：lucky/.test(banner.innerHTML)
       && /IPAM 嫌疑：clash/.test(banner.innerHTML), banner.innerHTML);
    ok("alerts 文案转义（note 里的标签不原样进 DOM）",
       banner.innerHTML.indexOf("<b>2.27.2</b>") < 0
       && banner.innerHTML.indexOf("&lt;b&gt;") >= 0, banner.innerHTML);
    ok("alerts 带清除按钮（intent/ipam 各一）",
       /data-kind="intent" data-id="j1:lucky"/.test(banner.innerHTML)
       && /data-kind="ipam" data-id="m1"/.test(banner.innerHTML),
       banner.innerHTML);
  }


  console.log("\n=== K. 第四批：autorun 需确认 + 抽屉代次/SSE/演练开关（中-15/低-10）===");
  {
    const app = boot({ search: "?autorun=check&autocheck=0" });
    await sleep(900);
    ok("中-15 ?autorun=check 不自动发起检测（需点击确认）",
       app.calls("/api/check").length === 0, app.calls("/api/check"));
    ok("低-10 抽屉异步代次校验存在", /drawerGen/.test(SRC));
    ok("低-10 SSE onerror 复位 busy（不只 readyState=2）",
       /onerror[\s\S]{0,600}busy/.test(SRC) && !/readyState === 2/.test(SRC));
    ok("低-10 演练开关 localStorage 优先于服务端默认",
       /ikuai_dry_run/.test(SRC) && /localStorage/.test(SRC));
  }

  console.log("\n----------------------------------------");
  console.log("通过 " + PASS + " 项，失败 " + FAIL + " 项");
  process.exit(FAIL ? 1 : 0);
})().catch((e) => {
  console.error("测试脚本异常：", e);
  process.exit(1);
});
