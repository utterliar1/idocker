/* =====================================================================
 * 爱快 API 抓包脚本  (capture-ikuai-api.js)
 * ---------------------------------------------------------------------
 * 用途：把爱快后台发往 /Action/ 的请求记录下来，导出成 JSON 供人工
 *       分析接口形状。记录前会对密码 / token / cookie 类字段脱敏，
 *       导出文件仍应视为敏感文件（已加入 .gitignore，不要入库或外发）。
 *
 * 用法：
 *   1. 浏览器登录爱快后台（4.0 / 3.7 都适用）
 *   2. 按 F12 打开开发者工具，切到「Console / 控制台」
 *   3. 把整个文件的内容粘贴进去，回车
 *   4. 看到 "[iKuai] 抓包已启动" 后，在页面里手动操作一遍：
 *        镜像管理 → 下载/拉取一个新版本镜像
 *        容器列表 → 停止、删除旧容器
 *        容器列表 → 新建容器（配置和原来一样），保存并启用
 *   5. 回到 Console 执行：  __IKUAI_CAP__.dump()
 *      → 自动下载 ikuai-api-capture.json（已脱敏，仅供人工对照接口）
 * ===================================================================== */
(function () {
  if (window.__IKUAI_CAP__) {
    console.log("%c[iKuai] 抓包已经在运行中，用 __IKUAI_CAP__.dump() 导出即可", "color:#c60");
    return;
  }

  var records = [];
  var PREFIX = "/Action/";

  /* ---- 脱敏：记录与打印前一律打码，绝不落明文凭据 ----
   * 登录 body 里有 passwd(md5) 与 pass(base64("salt_11"+明文)，可逆)，
   * 请求头里可能有 Authorization / Cookie。旧版原样记录并导出，
   * 文件又不在 .gitignore 里，一次误提交就把路由器密码送进仓库。 */
  var SENSITIVE_KEY = /(pass|passwd|password|pwd|token|secret|authorization|cookie|sess|session|credential)/i;
  var MASK = "***";

  function sanitizeValue(key, value) {
    if (SENSITIVE_KEY.test(String(key || ""))) return MASK;
    if (Array.isArray(value)) {
      return value.map(function (v) { return sanitizeValue("", v); });
    }
    if (value && typeof value === "object") {
      var out = {};
      Object.keys(value).forEach(function (k) { out[k] = sanitizeValue(k, value[k]); });
      return out;
    }
    return value;
  }

  function sanitizeHeaders(headers) {
    var out = {};
    Object.keys(headers || {}).forEach(function (k) {
      out[k] = SENSITIVE_KEY.test(k) ? MASK : headers[k];
    });
    return out;
  }

  function sanitizeBody(body) {
    if (body === undefined || body === null) return null;
    var text = String(body);
    try {
      return JSON.stringify(sanitizeValue("", JSON.parse(text)));
    } catch (e) {
      // 非 JSON（表单编码等）：按 key=value / "key":"value" 形状打码
      return text
        .replace(/("(?:[^"]*(?:pass|passwd|password|pwd|token|secret|authorization|cookie|sess|session|credential)[^"]*)"\s*:\s*")[^"]*(")/gi, "$1" + MASK + "$2")
        .replace(/((?:^|[&;])[^=&;]*(?:pass|passwd|password|pwd|token|secret|authorization|cookie|sess|session|credential)[^=&;]*=)[^&;]*/gi, "$1" + MASK);
    }
  }

  function sanitizeUrl(url) {
    return String(url || "").replace(
      /([?&][^=&]*(?:pass|passwd|password|pwd|token|secret|authorization|cookie|sess|session|credential)[^=&]*=)[^&]*/gi,
      "$1" + MASK);
  }

  function pickHeaders(h) {
    var out = {};
    try {
      if (!h) return out;
      if (typeof Headers !== "undefined" && h instanceof Headers) {
        h.forEach(function (v, k) { out[k] = v; });
      } else if (Array.isArray(h)) {
        h.forEach(function (p) { out[p[0]] = p[1]; });
      } else {
        Object.keys(h).forEach(function (k) { out[k] = h[k]; });
      }
    } catch (e) {}
    return out;
  }

  function record(url, method, headers, body) {
    var u = String(url || "");
    if (u.indexOf(PREFIX) === -1) return;
    var clean = {
      url: sanitizeUrl(u),
      method: String(method || "POST").toUpperCase(),
      headers: sanitizeHeaders(headers || {}),
      body: sanitizeBody(body),
      time: Date.now()
    };
    records.push(clean);
    console.log(
      "%c[iKuai #" + records.length + "]%c " + clean.method + " " + clean.url,
      "color:#0a0;font-weight:bold", "color:inherit",
      clean.body ? "\n   " + String(clean.body).slice(0, 500) : ""
    );
  }

  /* ---- hook fetch ---- */
  var origFetch = window.fetch;
  if (origFetch) {
    window.fetch = function (input, init) {
      try {
        var url = typeof input === "string" ? input : (input && input.url);
        var method = (init && init.method) || (input && input.method) || "GET";
        record(url, method, pickHeaders(init && init.headers), init && init.body ? String(init.body) : null);
      } catch (e) {}
      return origFetch.apply(this, arguments);
    };
  }

  /* ---- hook XMLHttpRequest ---- */
  var origOpen = XMLHttpRequest.prototype.open;
  var origSend = XMLHttpRequest.prototype.send;
  var origSetHeader = XMLHttpRequest.prototype.setRequestHeader;

  XMLHttpRequest.prototype.open = function (m, u) {
    this.__ik = { method: m, url: u, headers: {} };
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
    try { if (this.__ik) this.__ik.headers[k] = v; } catch (e) {}
    return origSetHeader.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (b) {
    try {
      if (this.__ik) {
        record(this.__ik.url, this.__ik.method, this.__ik.headers, b === undefined || b === null ? null : String(b));
      }
    } catch (e) {}
    return origSend.apply(this, arguments);
  };

  window.__IKUAI_CAP__ = {
    records: records,
    /* 导出并下载 JSON */
    dump: function (filename) {
      var payload = {
        exported_at: new Date().toISOString(),
        page: location.href,
        count: records.length,
        records: records
      };
      var txt = JSON.stringify(payload, null, 2);
      try {
        var a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([txt], { type: "application/json" }));
        a.download = (filename || "ikuai-api-capture") + ".json";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
      } catch (e) {
        console.warn("[iKuai] 自动下载失败，请手动复制下面返回的文本");
      }
      console.log("%c[iKuai] 已导出 " + records.length + " 条记录", "color:#0a0;font-weight:bold");
      return txt;
    },
    /* 只打印，不下载 */
    show: function () {
      records.forEach(function (r, i) {
        console.log("#" + (i + 1) + " " + r.method + " " + r.url + "\n" + r.body);
      });
      return records;
    },
    clear: function () {
      records.length = 0;
      console.log("[iKuai] 记录已清空");
    }
  };

  console.log(
    "%c[iKuai] 抓包已启动%c\n" +
    "  1) 现在去页面里完整操作一遍：下载镜像 → 停止/删除容器 → 新建容器 → 启用\n" +
    "  2) 完成后执行：__IKUAI_CAP__.dump()   （自动下载 JSON）\n" +
    "  3) 调试用：__IKUAI_CAP__.show() / __IKUAI_CAP__.clear()",
    "color:#0a0;font-weight:bold;font-size:14px", "color:inherit;font-size:12px"
  );
})();
