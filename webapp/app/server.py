#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
爱快 Docker 容器更新器 —— Web 服务（纯标准库，零第三方依赖）

为什么要零依赖：目标环境是飞牛 NAS 的 Docker，构建时若需要 pip 联网装包
容易失败。纯标准库可以让镜像用 python:alpine 直接跑，构建不依赖 PyPI。

接口
  GET  /                        前端页面
  GET  /login                   登录页（未登录时页面会被引导到这里）
  POST /api/login               提交账号密码，成功后下发会话 cookie
  POST /api/logout              退出登录，清掉会话 cookie
  GET  /static/<file>           静态资源
  GET  /api/health              健康检查（Docker HEALTHCHECK 用）
  GET  /api/overview            一次性拿容器/镜像/服务设置/配置/定时任务
  GET  /api/containers          容器列表
  GET  /api/images              本地镜像
  GET  /api/server              Docker 服务设置
  GET  /api/tags?image=xxx      查询镜像可用版本
  GET  /api/history             历史任务列表（摘要，不含日志明细）
  GET  /api/history/<id>        单条历史详情（含完整日志，供事后回看）
  GET  /api/settings            设置（下载超时）+ 定时任务
  POST /api/settings            保存设置 {pull_timeout: 1800}
  POST /api/schedules           定时任务增删改查/启停/立即执行
  GET  /api/jobs/<id>           任务快照
  GET  /api/jobs/<id>/stream    任务的 SSE 事件流（流程图实时驱动）
  POST /api/check               启动版本检测任务
  POST /api/update              启动更新任务 {containers:[...], tag:""}
"""

import base64
import hashlib
import hmac
import html
import inspect
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")

sys.path.insert(0, HERE)
import audit as AU             # noqa: E402
import docker_ops as D        # noqa: E402
import ikuai_api as A          # noqa: E402
import jobs as J               # noqa: E402
import notify as N             # noqa: E402
import scheduler as SC         # noqa: E402
import store as S              # noqa: E402

VERSION = "1.6.10"
CFG = A.load_config()
MANAGER = J.JobManager(CFG)
# 持久化设置：页面里改的下载超时、定时任务、通知时机都落在这里（Docker 卷 /data）
STORE = S.Store(os.path.join(CFG.get("data_dir") or "/data", "settings.json"),
                default_timeout=CFG.get("pull_timeout"),
                default_notify_mode=N.default_mode())
# 页面上的设置优先级高于环境变量，这样不改容器就能调参数
CFG["pull_timeout"] = STORE.get_pull_timeout()
SCHEDULER = SC.Scheduler(STORE, MANAGER)


def _on_job_finish(job):
    """任务收尾：先回写定时任务结果，再发通知。

    通知是异步的（见 notify.notify_job），webhook 那头慢或挂掉都不会拖住这里。
    """
    # 任务结束会改变容器/检测结论：昂贵 GET 的短缓存必须失效，
    # 否则前端收到 done 后刷新仍可能看到任务结束前的陈旧概览。
    invalidate_get_cache()
    try:
        SCHEDULER.on_job_finish(job)
    finally:
        try:
            N.notify_job(job, STORE, VERSION)
        except Exception as e:                              # noqa: BLE001
            sys.stderr.write("[idocker] 通知发送失败：%s\n" % e)


MANAGER.set_on_finish(_on_job_finish)

# 管理动作的审计流水（/data/audit.json）
AUDIT = AU.Audit(os.path.join(CFG.get("data_dir") or "/data", "audit.json"))


def audit_add(action, target="", detail="", ok=True, params=None, user=""):
    """记一条审计；审计写失败只报 stderr，绝不拖垮业务请求本身。

    params 的脱敏由 audit 层统一做（mask_params）；调用方仍须自律：
    登录类事件只传用户名/IP，密码永远不进 params/detail。
    """
    try:
        AUDIT.add(action, target, detail, ok=ok, params=params, user=user)
    except Exception as e:                                  # noqa: BLE001
        sys.stderr.write("[idocker] 审计写入失败（%s）：%s\n" % (action, e))


# 昂贵 GET 短缓存（中-17）：/api/overview、/api/stats、/api/tags 每次都要
# 新建爱快会话登录 + 多个接口，刷接口能把爱快登录一起打满。缓存 3 秒
# 已认证响应体（键含完整 path+query），同键并发只放一个去取数（单飞），
# 其余等它取完直接命中。写操作（POST 管理写/任务创建/设置变更）响应
# 发出前、以及任务结束时整体失效，页面不会看到更新后的陈旧状态；
# 代次号防止失效前已在取数的请求把旧结果重新塞回缓存。
# /api/health 不缓存（探活必须真实）。单用户管理台，响应体不含凭据。
GET_CACHE_TTL = 3.0
GET_CACHE_MAX_KEYS = 64
_get_cache = {}                     # key -> (过期时间戳, 响应体 bytes)
_get_cache_locks = {}               # key -> 单飞锁
_get_cache_lock = threading.Lock()
_get_cache_gen = 0


def invalidate_get_cache():
    global _get_cache_gen
    with _get_cache_lock:
        _get_cache.clear()
        _get_cache_gen += 1


def _get_cache_lookup(key):
    now = time.time()
    with _get_cache_lock:
        ent = _get_cache.get(key)
        if ent and ent[0] > now:
            return ent[1]
        if ent:
            _get_cache.pop(key, None)
    return None

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
}


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status
        self.message = message


# =================================================================
# 访问认证
#
# 早期版本用 HTTP Basic：浏览器弹出的是**原生账号框**，密码管理器
# （Chrome / Edge / 1Password / Bitwarden……）识别不了这种框，所以既不会
# 提示保存、也没法自动填充，每次都得手打一遍。
#
# 现在换成标准的「登录页 + 表单 POST + 会话 cookie」：页面上是真正的
# <form>，账号/密码框带 autocomplete="username" / "current-password"，
# 浏览器和密码管理器都能正常识别、保存、一键填充。
#
# 兼容：Authorization: Basic 头照旧接受（curl、脚本、旧书签、CI 都不受影响）。
# =================================================================
COOKIE_NAME = "idocker_session"
SESSION_TTL = 3 * 24 * 3600        # 登录状态保持 3 天（中-3：缩短泄露窗口）
LOGIN_MAX_FAILS = 5                # 同一来源连续失败次数上限
LOGIN_LOCK_SECONDS = 60            # 触发上限后锁多久
LOGIN_FAILS_MAX_KEYS = 512         # 失败记录表最多保留多少个来源，防无界增长
LOGIN_ATTEMPT_MAX = 60             # 表单登录尝试频率上限（同 IP 每窗口次数）
LOGIN_ATTEMPT_WINDOW = 60          # 尝试频率窗口（秒）；成功也计数，挡脚本刷登录口
# 注：Basic 认证是逐请求鉴权（脚本轮询会合法地高频），不套尝试频率上限，
# 只共用失败锁定表；表单登录 60 次/分钟足够宽松（真正的爆破
# 防线是上面的 5 次失败锁 60 秒，这里只挡脚本刷登录口本身）。
# 反代场景下所有来源同一 IP 时该上限为全站共享，单用户管理台可接受。
MAX_BODY_BYTES = 1 << 20           # 请求体上限 1 MiB，挡住超大 Content-Length 打满内存

_login_fails = {}                  # ip -> {"n": 失败次数, "until": 解锁时间戳}
_login_attempts = {}               # ip -> [表单登录尝试时间戳]
_login_locked_audit = {}           # ip -> 上次「锁定期内尝试」审计时间（节流）
_login_lock = threading.Lock()


def _digest_eq(a, b):
    """定长比较，且先统一编码为 bytes。

    为什么要编码：``hmac.compare_digest`` 不接受含非 ASCII 字符的 ``str``，
    会直接抛 ``TypeError: comparing strings with non-ASCII characters``。
    密码里带中文 / emoji 时，登录页会 500、Basic 认证会永远失败。
    编成 UTF-8 bytes 后比较的是同样的字节序列，安全性不变。
    """
    return hmac.compare_digest(str(a if a is not None else "").encode("utf-8"),
                               str(b if b is not None else "").encode("utf-8"))


AUTH_MIN_PASS_LEN = 12             # 短于此只告警不拒绝（避免升级把人锁在外面）
# compose / .env.example / README 里出现过的占位符。照抄没改就等于
# 用公开已知的口令挂在网上，必须 fail-closed，而不是当真密码用。
AUTH_PLACEHOLDER_PASSES = frozenset([
    "请改成访问密码", "请改成你的密码", "你自己设一个访问密码",
    "你的网页访问密码", "你的爱快密码", "你的爱快登录密码",
])


def _auth_user():
    return os.environ.get("AUTH_USER") or ""


def _auth_pass():
    return os.environ.get("AUTH_PASS") or ""


def auth_enabled():
    """账号或密码任一被设置，就视为「打算开认证」。

    早期只看 AUTH_USER：只设 AUTH_PASS、漏设 AUTH_USER 时认证全开
    且无任何提示，用户以为开了、实际裸奔。现在单边配置走
    auth_misconfigured() 的 fail-closed 路径。
    """
    return bool(_auth_user() or _auth_pass())


def auth_placeholder_pass():
    return _auth_pass() in AUTH_PLACEHOLDER_PASSES


def auth_misconfigured():
    """认证配置错误 —— 必须 fail-closed，拒绝一切登录。

    三种形态：只设账号没设密码（空密码后门）、只设密码没设账号
    （早期会全开）、密码还是文档占位符（公开已知口令）。
    不退出进程：服务保持应答、health 仍可探活，改好 .env 重启即可，
    不会陷入崩溃循环；但部署前必须先确认 .env 已设强密码，
    否则升级后会被自己锁在外面（见部署说明）。
    """
    if not auth_enabled():
        return False
    if not _auth_user() or not _auth_pass():
        return True
    return auth_placeholder_pass()


def auth_warnings():
    """启动时要大声说出来的认证问题（空列表 = 没问题）。"""
    out = []
    if not auth_enabled():
        out.append("⚠⚠ 访问认证未开启（AUTH_USER / AUTH_PASS 都未设置）："
                   "任何能连到本端口的人都能操作路由器 Docker，"
                   "切勿暴露到公网，内网使用也请尽快设置强密码")
    elif not _auth_user():
        out.append("⚠ 已设置 AUTH_PASS 但未设置 AUTH_USER：出于安全一律拒绝登录，"
                   "请补上 AUTH_USER 后重启容器")
    elif not _auth_pass():
        out.append("⚠ 已设置 AUTH_USER 但未设置 AUTH_PASS：出于安全一律拒绝登录，"
                   "请补上 AUTH_PASS 后重启容器")
    elif auth_placeholder_pass():
        out.append("⚠ AUTH_PASS 还是文档占位符（公开已知口令）：出于安全一律拒绝登录，"
                   "请在 .env 里改成自己设的强密码后重启容器")
    elif len(_auth_pass()) < AUTH_MIN_PASS_LEN:
        out.append("⚠ AUTH_PASS 长度不足 %d 位：本服务可能经反代暴露公网，"
                   "Basic 与表单登录都有在线爆破风险，建议换成长密码"
                   % AUTH_MIN_PASS_LEN)
    ikuai_pass = os.environ.get("IKUAI_PASS") or ""
    if ikuai_pass in AUTH_PLACEHOLDER_PASSES:
        out.append("⚠ IKUAI_PASS 还是文档占位符：请在 .env 里改成爱快真实登录密码")
    return out


# 会话状态落盘 /data/session.json（600）：随机签名密钥 + 会话代次 + 已撤销
# token id。密钥与登录密码解耦（中-3）：泄露的 token 签名不能离线爆破密码；
# 登出把该 token 的 jti 记入撤销表，重启不丢；改密码不再自动踢掉所有会话，
# 要全量撤销就删掉这个文件（或调 revoke_all_sessions 递增代次）后重启。
# env SESSION_SECRET 可覆盖文件里的密钥（多实例/外部注入时用），撤销表仍落盘。
_session_lock = threading.Lock()


def _session_state_path():
    return os.path.join(CFG.get("data_dir") or "/data", "session.json")


def _load_session_state():
    """读会话状态；不存在/损坏就生成新密钥落盘（旧会话随之失效，属预期）。"""
    path = _session_state_path()
    state = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:                                       # noqa: BLE001
        state = None
    if not isinstance(state, dict) or not state.get("secret"):
        state = {"secret": secrets.token_hex(32), "gen": 1, "revoked": {}}
        _save_session_state(state)
        return state
    state.setdefault("gen", 1)
    if not isinstance(state.get("revoked"), dict):
        state["revoked"] = {}
    return state


def _save_session_state(state):
    path = _session_state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _session_secret(state):
    env = os.environ.get("SESSION_SECRET") or ""
    if env:
        return hashlib.sha256(("idocker-session-secret-v2|" + env).encode("utf-8")).digest()
    return bytes.fromhex(state["secret"])


def _user_hash(user):
    return hashlib.sha256(("idocker-user|" + str(user)).encode("utf-8")).hexdigest()[:16]


def make_session_token(user, ttl=SESSION_TTL):
    """生成 v2 token：随机 jti + 用户名哈希 + 过期 + 代次，HMAC 签名。

    不含明文用户名；签名密钥是随机值，与密码无关。
    """
    with _session_lock:
        state = _load_session_state()
        exp = int(time.time()) + int(ttl)
        payload = "v2|%s|%s|%d|%d" % (secrets.token_hex(16), _user_hash(user),
                                      exp, int(state["gen"]))
        sig = hmac.new(_session_secret(state), payload.encode("utf-8"),
                       hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(
        ("%s|%s" % (payload, sig)).encode("utf-8")).decode("ascii")


def _parse_session_token(token):
    """验签并拆 token；签名不对/格式不对返回 None（不查过期与撤销）。"""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    except Exception:                                       # noqa: BLE001
        return None
    payload, _, sig = raw.rpartition("|")
    parts = payload.split("|")
    if len(parts) != 5 or parts[0] != "v2" or not sig:
        return None
    with _session_lock:
        state = _load_session_state()
        want = hmac.new(_session_secret(state), payload.encode("utf-8"),
                        hashlib.sha256).hexdigest()
    if not _digest_eq(sig, want):
        return None
    try:
        return {"jti": parts[1], "uh": parts[2], "exp": int(parts[3]),
                "gen": int(parts[4]), "state": state}
    except ValueError:
        return None


def read_session_token(token):
    """校验签名、有效期、代次与撤销表，通过则返回当前用户名，否则 None。"""
    info = _parse_session_token(token)
    if not info or info["exp"] < time.time():
        return None
    state = info["state"]
    if info["gen"] != int(state["gen"]):
        return None
    if info["jti"] in state["revoked"]:
        return None
    if not _digest_eq(info["uh"], _user_hash(_auth_user())):
        return None
    return _auth_user()


def revoke_session_token(token):
    """登出撤销：把该 token 的 jti 记入撤销表落盘，旧 cookie 立即失效。"""
    info = _parse_session_token(token)
    if not info:
        return
    with _session_lock:
        state = _load_session_state()
        now = int(time.time())
        state["revoked"] = {k: v for k, v in state["revoked"].items()
                            if isinstance(v, (int, float)) and v > now}
        state["revoked"][info["jti"]] = info["exp"]
        _save_session_state(state)


def revoke_all_sessions():
    """全量撤销：递增会话代次，所有已发 token 立即失效。"""
    with _session_lock:
        state = _load_session_state()
        state["gen"] = int(state["gen"]) + 1
        state["revoked"] = {}
        _save_session_state(state)


def parse_cookies(header):
    out = {}
    for part in (header or "").split(";"):
        key, _, val = part.partition("=")
        key = key.strip()
        if key:
            out[key] = val.strip()
    return out


def safe_next(value):
    """只接受站内相对路径，挡掉 //evil.com 这类开放重定向。"""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or value.startswith("/\\"):
        return "/"
    return value


def login_locked_for(ip):
    """返回剩余锁定秒数（0 = 没被锁）。"""
    with _login_lock:
        rec = _login_fails.get(ip)
        if not rec:
            return 0
        left = rec.get("until", 0) - time.time()
        return int(left) + 1 if left > 0 else 0


def note_login_fail(ip):
    now = time.time()
    with _login_lock:
        # 顺手清理：过期且未在锁定期内的记录直接删掉；表太大时按最旧淘汰。
        # 否则这个字典只增不减，反代场景下所有请求同一 IP，问题更明显。
        if len(_login_fails) >= LOGIN_FAILS_MAX_KEYS:
            for k, v in list(_login_fails.items()):
                if v.get("until", 0) < now and not v.get("n"):
                    _login_fails.pop(k, None)
            while len(_login_fails) > LOGIN_FAILS_MAX_KEYS:
                oldest = min(_login_fails.items(), key=lambda kv: kv[1].get("until", 0))[0]
                if oldest == ip:
                    break
                _login_fails.pop(oldest, None)
        rec = _login_fails.setdefault(ip, {"n": 0, "until": 0})
        rec["n"] += 1
        if rec["n"] >= LOGIN_MAX_FAILS:
            rec["until"] = now + LOGIN_LOCK_SECONDS
            rec["n"] = 0
        return rec


def clear_login_fails(ip):
    with _login_lock:
        _login_fails.pop(ip, None)


def note_login_attempt(ip):
    """表单登录尝试频率检查：窗口内超上限返回 False（不计数失败）。"""
    now = time.time()
    with _login_lock:
        if ip not in _login_attempts and len(_login_attempts) >= LOGIN_FAILS_MAX_KEYS:
            for k in [k for k, v in _login_attempts.items()
                      if not v or v[-1] < now - LOGIN_ATTEMPT_WINDOW]:
                _login_attempts.pop(k, None)
            while len(_login_attempts) >= LOGIN_FAILS_MAX_KEYS:
                _login_attempts.pop(next(iter(_login_attempts)), None)
        hits = [t for t in _login_attempts.get(ip, [])
                if t > now - LOGIN_ATTEMPT_WINDOW]
        if len(hits) >= LOGIN_ATTEMPT_MAX:
            _login_attempts[ip] = hits
            return False
        hits.append(now)
        _login_attempts[ip] = hits
        return True


def audit_locked_login(ip, username, method):
    """锁定期/限流期内的登录尝试也留痕，但同 IP 每分钟至多一条，
    免得攻击者用审计 churn 把旧记录挤出审计文件。"""
    now = time.time()
    with _login_lock:
        if now - _login_locked_audit.get(ip, 0) < LOGIN_LOCK_SECONDS:
            return
        if len(_login_locked_audit) >= LOGIN_FAILS_MAX_KEYS:
            _login_locked_audit.clear()
        _login_locked_audit[ip] = now
    audit_add("auth.login.failed", username or "",
              "锁定期/限流期内尝试登录，来源 %s（%s）" % (ip, method),
              ok=False, params={"ip": ip, "username": username or "",
                                "method": method, "locked": True},
              user=username or "")


LOGIN_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>登录 · 爱快 Docker 容器更新器</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>&#128051;</text></svg>">
<style>
:root {
  --bg: #f5f7fa; --card: #fff; --border: #e4e7ec; --text: #101828;
  --muted: #667085; --primary: #2563eb; --danger: #dc2626; --danger-soft: #fef3f2;
}
* { box-sizing: border-box; }
body {
  margin: 0; min-height: 100vh; display: flex; align-items: center;
  justify-content: center; padding: 24px;
  background: var(--bg); color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
               "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  font-size: 14px; line-height: 1.5; -webkit-font-smoothing: antialiased;
}
.card {
  width: 100%; max-width: 360px; background: var(--card);
  border: 1px solid var(--border); border-radius: 12px; padding: 28px 26px 26px;
  box-shadow: 0 1px 3px rgba(16,24,40,.06), 0 1px 2px rgba(16,24,40,.04);
}
.logo { font-size: 30px; line-height: 1; }
h1 { font-size: 17px; margin: 12px 0 4px; }
.sub { margin: 0 0 20px; color: var(--muted); font-size: 13px; }
.err {
  background: var(--danger-soft); border: 1px solid #fecdca; color: #b42318;
  border-radius: 8px; padding: 9px 11px; font-size: 13px; margin-bottom: 16px;
}
label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
input[type=text], input[type=password] {
  width: 100%; padding: 9px 11px; margin-bottom: 14px; font-size: 14px;
  color: var(--text); background: #fff;
  border: 1px solid #d0d5dd; border-radius: 8px; outline: none;
}
input[type=text]:focus, input[type=password]:focus {
  border-color: var(--primary); box-shadow: 0 0 0 3px rgba(37,99,235,.12);
}
button {
  width: 100%; padding: 10px; font-size: 14px; font-weight: 500; color: #fff;
  background: var(--primary); border: 0; border-radius: 8px; cursor: pointer;
}
button:hover { background: #1d4ed8; }
.tip { margin: 16px 0 0; font-size: 12px; color: var(--muted); }
</style>
</head>
<body>
<main class="card">
  <div class="logo">&#128051;</div>
  <h1>爱快 Docker 容器更新器</h1>
  <p class="sub">请登录后继续</p>
  {{ERROR}}
  <form method="post" action="/api/login" autocomplete="on">
    <label for="username">账号</label>
    <input id="username" name="username" type="text" value="{{USERNAME}}"
           autocomplete="username" autocapitalize="none" autocorrect="off"
           spellcheck="false" required autofocus>
    <label for="password">密码</label>
    <input id="password" name="password" type="password"
           autocomplete="current-password" required>
    <input type="hidden" name="next" value="{{NEXT}}">
    <button type="submit">登录</button>
  </form>
  <p class="tip">登录状态保持 3 天。浏览器 / 密码管理器会提示保存，下次可自动填充。</p>
</main>
</body>
</html>
"""


def render_login_page(error="", username="", next_url="/"):
    """渲染登录页。

    刻意用占位符替换而不是 %-格式化：页面里的 CSS 有大量 `100%`，
    走 %-格式化会被当成格式符直接抛异常。
    """
    block = '<div class="err">%s</div>' % html.escape(error) if error else ""
    return (LOGIN_PAGE
            .replace("{{ERROR}}", block)
            .replace("{{USERNAME}}", html.escape(username or "", quote=True))
            .replace("{{NEXT}}", html.escape(safe_next(next_url), quote=True)))


def history_brief(h):
    """历史列表用的摘要：不带日志明细，只给行数。

    明细单独走 /api/history/<id> 取 —— 否则列表一次要回几百 KB。
    """
    out = {k: v for k, v in h.items() if k != "logs"}
    out["log_count"] = len(h.get("logs") or [])
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "IKuaiDockerUpdater/" + VERSION
    protocol_version = "HTTP/1.0"          # SSE 需要流式响应，1.0 更省心
    # 请求 socket 超时（中-17）：慢速连接（slow-loris）读请求行/头/体
    # 每步至多等 30 秒，不再无限占线程。超时只作用于 socket 读写，
    # 管理写在服务端计算期间（拉镜像等待等）不读 socket，不受影响；
    # SSE 长连接在 _stream_job 里单独禁用读超时（它自带 10 分钟闲置上限）。
    timeout = 30

    # -- 基础工具 --------------------------------------------------
    def log_message(self, fmt, *args):
        if os.environ.get("DEBUG"):
            sys.stderr.write("[%s] %s\n" % (now_str(), fmt % args))

    def _client_ip(self):
        # 内网直连场景，不解析 X-Forwarded-For：那个头客户端可以随便编，
        # 拿它做限速等于把限速关掉。
        return self.client_address[0] if self.client_address else "?"

    def _is_https(self):
        """请求是否经 HTTPS 到达：反代的 X-Forwarded-Proto，或 env 强制。

        COOKIE_SECURE=1 时无条件按 HTTPS 处理（只经 HTTPS 反代暴露时用）；
        局域网 HTTP 直连不加 Secure，否则浏览器不回传 cookie、登录不了。
        直连时客户端可伪造 X-Forwarded-Proto，但影响仅限于自己这条响应
        （拿到 Secure cookie / HSTS 头，HSTS 在 HTTP 下浏览器直接忽略）。
        """
        if (os.environ.get("COOKIE_SECURE") or "").strip().lower() in ("1", "true", "yes"):
            return True
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _host_ok(self):
        """Host 白名单（中-1，防 DNS rebinding）。env ALLOWED_HOSTS 未设不启用。

        逗号分隔，条目可写域名（任意端口）、域名:端口、IP、IP:端口，
        也支持 *.example.com 通配子域。启用后记得把反代域名、局域网 IP、
        以及健康检查用的 localhost 都列进去，否则会被自己挡在外面。
        """
        raw = (os.environ.get("ALLOWED_HOSTS") or "").strip()
        if not raw:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        try:
            split = urllib.parse.urlsplit("//" + host)
            hostname, port = split.hostname or "", split.port
        except ValueError:
            return False
        for entry in raw.split(","):
            entry = entry.strip().lower()
            if not entry:
                continue
            if entry.startswith("*."):
                if hostname.endswith(entry[1:]) and hostname != entry[2:]:
                    return True
                continue
            try:
                esplit = urllib.parse.urlsplit("//" + entry)
                ehost, eport = esplit.hostname or entry, esplit.port
            except ValueError:
                continue
            if ehost == hostname and (eport is None or eport == port):
                return True
        return False

    def send_response(self, code, message=None):
        super().send_response(code, message)
        # 安全响应头（低-3 顺带）：管理台不该被 iframe 嵌套、不该被嗅探类型。
        # 前端无 iframe 需求（已核对 static/），DENY + frame-ancestors 双写
        # 兼容老浏览器。HSTS 只在 HTTPS 下发，不带 includeSubDomains/preload，
        # 避免影响同域下其他服务。
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        if self._is_https():
            self.send_header("Strict-Transport-Security", "max-age=15552000")

    def _auth_ok(self):
        if not auth_enabled():
            return True
        want_user = _auth_user()
        want_pass = _auth_pass()
        # 配置错误（单边设置 / 占位符密码）必须拒绝一切登录
        # （fail-closed），否则空账号+密码、或公开已知占位符即可进入。
        if auth_misconfigured():
            return False

        # 1) 会话 cookie —— 登录页表单写入的，浏览器会自动带上
        token = parse_cookies(self.headers.get("Cookie")).get(COOKIE_NAME)
        if token:
            user = read_session_token(token)
            if user and _digest_eq(user, want_user):
                return True

        # 2) 仍然接受 Basic 头：curl、脚本、旧书签、CI 都不受影响。
        #    但失败必须与表单登录共用同一张限流表 —— 早期 Basic 不计数，
        #    公网上对任意 /api/* 带 Basic 头就能无限猜密码，表单的
        #    「5 次锁 60 秒」形同虚设。锁定期内连正确密码也先挡住，
        #    与表单路径口径一致；成功则清掉失败记录。
        header = self.headers.get("Authorization") or ""
        if header.startswith("Basic "):
            ip = self._client_ip()
            # 先拆出用户名供审计（只记用户名/IP，密码绝不进审计）；
            # Basic 是逐请求鉴权，成功不逐条记（脚本轮询会刷爆审计），
            # 失败/锁定必须记 —— 这正是爆破尝试的留痕。
            user = ""
            try:
                raw = base64.b64decode(header[6:], validate=True).decode("utf-8", "replace")
                user, sep, pw = raw.partition(":")
            except Exception:                                   # noqa: BLE001
                sep, pw = "", ""
            if login_locked_for(ip):
                audit_locked_login(ip, user, "basic")
                return False
            if sep and _digest_eq(user, want_user) and _digest_eq(pw, want_pass):
                clear_login_fails(ip)
                return True
            note_login_fail(ip)
            audit_add("auth.login.failed", user,
                      "Basic 认证失败，来源 %s" % ip, ok=False,
                      params={"ip": ip, "username": user, "method": "basic"},
                      user=user)
            return False
        return False

    def _csrf_ok(self):
        """对状态变更请求做最轻量的 CSRF 加固。

        真正的防线是 cookie 的 SameSite=Lax（跨站发起的表单/POST 不会带 cookie）。
        这里再加一道：**只要浏览器带了 Origin 头**，就必须与本机 Host 同源。
        curl / 脚本不带 Origin，照旧放行，不影响自动化。
        """
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            host = urllib.parse.urlparse(origin).netloc
        except Exception:                                       # noqa: BLE001
            return False
        return host == (self.headers.get("Host") or "").strip()

    # -- 认证相关的响应工具 ----------------------------------------
    def _user(self):
        """当前登录用户名（用于审计）。没开认证时返回空串。"""
        try:
            token = parse_cookies(self.headers.get("Cookie")).get(COOKIE_NAME)
            return read_session_token(token) or ""
        except Exception:                                       # noqa: BLE001
            return ""

    def _audited(self, action, target, params, fn):
        """执行一次管理动作并记账。

        失败也要记：管理台里「点了删除但被拒绝」本身就是需要留痕的事件。
        管理写与 update/check 任务共享写锁（中-9）：任务在跑时直接拒绝
        （409，明说原因），不排队 —— 搬运中间态里删镜像/停容器正是把
        容器卡进「已删未建」的路径。被拒绝也记审计。
        """
        try:
            MANAGER.acquire_mgmt_write()
        except J.BusyError as e:
            audit_add(action, target, str(e), ok=False, params=params,
                      user=self._user())
            raise ApiError(str(e), 409)
        try:
            result = with_client(fn)
        except (D.OpError, A.IKuaiError) as e:
            audit_add(action, target, str(e), ok=False, params=params,
                      user=self._user())
            raise
        except Exception as e:                              # noqa: BLE001
            # 非预期异常同样留痕再抛：管理写可能已部分生效，
            # 「点了但 500」不能在审计里无声消失。
            audit_add(action, target, "%s: %s" % (type(e).__name__, e),
                      ok=False, params=params, user=self._user())
            raise
        finally:
            MANAGER.release_mgmt_write()
            # 写操作可能已改变状态（哪怕最终报错）：昂贵 GET 缓存失效，
            # 错误响应发出时 _send_json 还会再失效一次兜底。
            invalidate_get_cache()
        ok, detail = True, "成功"
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
            ok, detail = result
        audit_add(action, target, detail, ok=ok, params=params, user=self._user())
        return result

    def _send_html(self, body, status=200):
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _redirect(self, location, status=302):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _deny(self):
        """未认证：接口回 401 JSON（前端据此跳登录页），页面直接引导到登录页。

        注意这里**不下发 WWW-Authenticate** —— 那正是浏览器弹原生账号框的
        触发条件，也是密码管理器没法自动填充的根源。
        """
        if urllib.parse.urlparse(self.path).path.startswith("/api/"):
            return self._send_error_json("未登录或登录已过期，请重新登录", 401)
        target = self.path if self.path.startswith("/") else "/"
        return self._redirect("/login?next=" + urllib.parse.quote(target, safe="/"))

    def _cookie_attrs(self):
        # 经 HTTPS（lucky 反代）下发 Secure，防 cookie 降级到 HTTP 被截；
        # 局域网 HTTP 直连不加，保持可登录（见 _is_https）。
        return "; Secure" if self._is_https() else ""

    def _set_session_cookie(self, user):
        self.send_header(
            "Set-Cookie",
            "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s"
            % (COOKIE_NAME, make_session_token(user), SESSION_TTL,
               self._cookie_attrs()))

    def _clear_session_cookie(self):
        self.send_header("Set-Cookie",
                         "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax%s"
                         % (COOKIE_NAME, self._cookie_attrs()))

    def _login_page(self, error="", username="", next_url="/"):
        return self._send_html(render_login_page(error, username, next_url),
                               status=200 if not error else 401)

    def _is_json_client(self):
        return (self.headers.get("Content-Type") or "").lower().startswith("application/json")

    def _read_body_bytes(self):
        """读请求体，并挡住超大 Content-Length（否则可被打满内存）。"""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise ApiError("请求体过大", 413)
        return self.rfile.read(length)

    def _do_login(self):
        # 登录在 do_POST 的主 try 之外，任何未捕获异常都会变成 500 + traceback。
        # 这里自带兜底（早期实测：非法 Content-Length 会让它直接 500）。
        try:
            return self._do_login_inner()
        except ApiError as e:
            return self._send_error_json(e.message, e.status)
        except Exception as e:                                  # noqa: BLE001
            return self._send_error_json("登录处理失败：%s: %s" % (type(e).__name__, e), 500)

    def _do_login_inner(self):
        ip = self._client_ip()
        if not note_login_attempt(ip):
            return self._login_failed(
                ip, "登录尝试过于频繁，请稍后再试", count=False)
        left = login_locked_for(ip)
        if left:
            return self._login_failed(ip, "尝试次数过多，请 %d 秒后再试" % left, count=False)

        raw = self._read_body_bytes()
        if self._is_json_client():
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                data = {}
        else:
            # 浏览器原生表单提交（application/x-www-form-urlencoded）
            data = {k: v[0] for k, v in
                    urllib.parse.parse_qs(raw.decode("utf-8", "replace")).items()}

        user = str(data.get("username") or "")
        pw = str(data.get("password") or "")
        next_url = safe_next(data.get("next"))

        if not auth_enabled():                  # 没开认证就不用登录
            return self._redirect(next_url)

        want_user = _auth_user()
        want_pass = _auth_pass()
        # 配置错误（单边设置 / 占位符密码）：一律拒绝，
        # 绝不放空账号、空密码或公开已知占位符进来
        if (not auth_misconfigured()
                and _digest_eq(user, want_user) and _digest_eq(pw, want_pass)):
            clear_login_fails(ip)
            audit_add("auth.login", user, "登录成功，来源 %s" % ip, ok=True,
                      params={"ip": ip, "username": user, "method": "form"},
                      user=user)
            self.send_response(302)
            self._set_session_cookie(user)
            self.send_header("Location", next_url)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        return self._login_failed(ip, "账号或密码不正确", user, next_url)

    def _login_failed(self, ip, message, username="", next_url="/", count=True):
        if count:
            note_login_fail(ip)
            # 爆破尝试留痕：只记来源 IP 与尝试的用户名，绝不记密码。
            audit_add("auth.login.failed", username or "",
                      "登录失败，来源 %s" % ip, ok=False,
                      params={"ip": ip, "username": username or "",
                              "method": "form"},
                      user=username or "")
        else:
            audit_locked_login(ip, username, "form")
        if self._is_json_client():
            return self._send_error_json(message, 401)
        # 表单提交：把登录页原样送回去并带上错误提示，用户名留着省得重打
        return self._login_page(message, username, next_url)

    def _do_logout(self):
        # 服务端撤销该会话（中-3）：只清客户端 cookie 的话，旧 token
        # 在 TTL 内仍可重放。撤销表落盘，重启不丢。
        token = parse_cookies(self.headers.get("Cookie")).get(COOKIE_NAME) or ""
        if token:
            user = self._user()
            audit_add("auth.logout", user,
                      "登出，来源 %s" % self._client_ip(), ok=True,
                      params={"ip": self._client_ip()}, user=user)
            try:
                revoke_session_token(token)
            except Exception:                               # noqa: BLE001
                pass
        if self._is_json_client():
            self.send_response(200)
            self._clear_session_cookie()
            body = json.dumps({"ok": True}).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(302)
        self._clear_session_cookie()
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, obj, status=200):
        # 写操作响应发出前失效昂贵 GET 缓存：管理写/任务创建/设置变更
        # 无论成功失败都可能已改变状态，随后页面刷新必须拿新数据。
        # 登录/登出不改变业务状态，不失效（免得爆破尝试顺带清缓存）。
        if getattr(self, "command", "") == "POST":
            path = urllib.parse.urlparse(self.path).path
            if path not in ("/api/login", "/api/logout"):
                invalidate_get_cache()
        self._send_json_bytes(
            json.dumps(obj, ensure_ascii=False).encode("utf-8"), status)

    def _send_json_bytes(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_cached_json(self, key, producer):
        """昂贵 GET 短缓存：命中直接回已认证响应体；未命中单飞取数。

        producer 抛异常时不缓存（错误不能被缓存 3 秒）；取数期间若有
        写操作失效过缓存（代次变化），结果照常返回但不回填。
        """
        body = _get_cache_lookup(key)
        if body is not None:
            return self._send_json_bytes(body)
        with _get_cache_lock:
            lock = _get_cache_locks.setdefault(key, threading.Lock())
            if len(_get_cache_locks) > 256:      # 防 tag 查询键无界增长
                for k in [k for k, v in _get_cache_locks.items()
                          if k != key and not v.locked()]:
                    _get_cache_locks.pop(k, None)
        with lock:
            body = _get_cache_lookup(key)
            if body is not None:
                return self._send_json_bytes(body)
            with _get_cache_lock:
                gen = _get_cache_gen
            body = json.dumps(producer(), ensure_ascii=False).encode("utf-8")
            with _get_cache_lock:
                if gen == _get_cache_gen:
                    if len(_get_cache) >= GET_CACHE_MAX_KEYS:
                        oldest = min(_get_cache.items(),
                                     key=lambda kv: kv[1][0])[0]
                        _get_cache.pop(oldest, None)
                    _get_cache[key] = (time.time() + GET_CACHE_TTL, body)
            return self._send_json_bytes(body)

    def _send_error_json(self, message, status=400):
        self._send_json({"ok": False, "error": str(message)}, status=status)

    def _read_json_body(self):
        raw = self._read_body_bytes()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError("请求体不是合法 JSON")

    def _serve_static(self, relpath):
        relpath = relpath.lstrip("/") or "index.html"
        target = os.path.normpath(os.path.join(STATIC_DIR, relpath))
        # 用 commonpath 而不是 startswith：后者会把 /static-evil 这类
        # 前缀相同的兄弟目录也放进来（当前调用方式虽逃不出，但属加固）。
        try:
            inside = os.path.commonpath([target, STATIC_DIR]) == STATIC_DIR
        except ValueError:                     # 不同盘符（Windows）
            inside = False
        if not inside or not os.path.isfile(target):
            self._send_error_json("资源不存在", 404)
            return
        with open(target, "rb") as f:
            body = f.read()
        ext = os.path.splitext(target)[1].lower()

        # 版本号塞进静态资源 URL：改完代码重启容器，浏览器/反代也不会拿旧的
        # app.js、style.css 出来（之前踩过：新版界面被缓存挡住，用户看到的还是旧图标）。
        cache = "no-cache"
        if ext == ".html":
            body = body.replace(b"__ASSET_V__", VERSION.encode("utf-8"))
            cache = "no-store"          # 入口页永远拿最新的，否则 ?v= 也救不了
        elif "?" in self.path or self.path.rstrip("/").endswith((".js", ".css")):
            # 带 ?v= 的资源可以放心长期缓存：换版本号就是换 URL
            cache = "public, max-age=31536000, immutable"

        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    # -- 入口 ------------------------------------------------------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if not self._host_ok():
            return self._send_error_json("Host 不在白名单内", 403)

        # 登录页必须放行，否则会陷入「要登录得先开页面、要开页面得先登录」的死循环
        if path == "/login":
            next_url = (query.get("next") or ["/"])[0]
            if self._auth_ok():
                return self._redirect(safe_next(next_url))
            return self._login_page("", next_url=next_url)

        if path == "/api/logout":
            # 登出 POST-only（中-1）：GET 退出链接可被跨站 <img> 触发，
            # 且旧实现鉴权前放行。前端本来就用 POST fetch。
            return self._send_error_json("登出请用 POST", 405)

        if not self._auth_ok():
            return self._deny()

        try:
            if path in ("/", "/index.html"):
                return self._serve_static("index.html")
            if path.startswith("/static/"):
                return self._serve_static(path[len("/static/"):])
            if path == "/api/health":
                # 探活不缓存：health 必须反映当下存活状态
                return self._send_json({"ok": True, "version": VERSION, "time": now_str()})
            if path == "/api/overview":
                return self._send_cached_json(
                    self.path, lambda: {"ok": True, "data": self._overview()})
            if path == "/api/containers":
                return self._send_json({"ok": True, "data": with_client(lambda ik: A.get_containers(ik))})

            # ---------- 管理台：容器详情 / 日志 ----------
            m = re.fullmatch(r"/api/containers/([^/]+)/logs", path)
            if m:
                name = urllib.parse.unquote(m.group(1))
                try:
                    minutes = int((query.get("minutes") or ["10"])[0])
                except (TypeError, ValueError):
                    minutes = 10
                lines = with_client(lambda ik: D.container_logs(ik, name, minutes=minutes))
                return self._send_json({"ok": True, "data": lines})
            m = re.fullmatch(r"/api/containers/([^/]+)", path)
            if m:
                name = urllib.parse.unquote(m.group(1))
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.container_detail(ik, name))})

            # ---------- 管理台：镜像在线搜索 ----------
            if path == "/api/images/search":
                kw = (query.get("keyword") or [""])[0]
                page = (query.get("page") or ["1"])[0]
                try:
                    page = max(1, int(page))
                except (TypeError, ValueError):
                    page = 1
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.image_search(ik, kw, page=page))})

            # ---------- 管理台：网络 / 编排 / 磁盘 / 审计 ----------
            if path == "/api/networks":
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.networks(ik))})
            if path == "/api/compose":
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.compose_list(ik))})
            m = re.fullmatch(r"/api/compose/([0-9A-Za-z_-]+)/logs", path)
            if m:
                cid = m.group(1)
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.compose_logs(ik, cid))})
            m = re.fullmatch(r"/api/compose/([0-9A-Za-z_-]+)", path)
            if m:
                cid = m.group(1)
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.compose_details(ik, cid))})
            if path == "/api/server/disks":
                return self._send_json({"ok": True,
                                        "data": with_client(lambda ik: D.server_disks(ik))})
            if path == "/api/stats":
                return self._send_cached_json(
                    self.path,
                    lambda: {"ok": True,
                             "data": with_client(lambda ik: D.stats_all(ik))})
            if path == "/api/audit":
                try:
                    limit = int((query.get("limit") or ["50"])[0])
                except (TypeError, ValueError):
                    limit = 50
                return self._send_json({"ok": True, "data": AUDIT.recent(max(1, min(limit, 300)))})
            if path == "/api/images":
                return self._send_json({"ok": True, "data": with_client(lambda ik: A.get_local_images(ik))})
            if path == "/api/server":
                return self._send_json({"ok": True, "data": with_client(lambda ik: A.get_server(ik))})
            if path == "/api/tags":
                image = (query.get("image") or [""])[0]
                if not image:
                    raise ApiError("缺少 image 参数")
                # 爱快那个「可用版本」接口对某些仓库恒返回空（实测 metacubex/mihomo），
                # 空了就退回加速源的 /tags/list —— 否则弹窗里只有一句「没查到版本列表」。
                def _tags_obj():
                    box = {"src": "none"}

                    def _tags(ik):
                        tags, src = A.list_tags(ik, CFG, image)
                        box["src"] = src
                        return tags

                    return {"ok": True, "data": with_client(_tags),
                            "source": box.get("src") or "none"}

                return self._send_cached_json(self.path, _tags_obj)
            if path == "/api/history":
                return self._send_json({"ok": True,
                                        "data": [history_brief(h) for h in MANAGER.history]})
            if path.startswith("/api/history/"):
                rec = MANAGER.find_history(path[len("/api/history/"):])
                if not rec:
                    raise ApiError("找不到这条历史记录（可能已被新的记录挤掉）", 404)
                return self._send_json({"ok": True, "data": rec})
            if path == "/api/settings":
                return self._send_json({"ok": True, "data": STORE.public()})
            if path == "/api/schedules":
                return self._send_json({"ok": True, "data": self._schedules_view()})
            if path == "/api/config":
                return self._send_json({"ok": True, "data": self._public_config()})
            m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
            if m:
                job = MANAGER.get(m.group(1))
                if not job:
                    raise ApiError("任务不存在", 404)
                return self._send_json({"ok": True, "data": job.snapshot()})
            m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/stream", path)
            if m:
                job = MANAGER.get(m.group(1))
                if not job:
                    raise ApiError("任务不存在", 404)
                return self._stream_job(job)
            self._send_error_json("未知接口 %s" % path, 404)
        except ApiError as e:
            self._send_error_json(e.message, e.status)
        except D.OpError as e:
            # 管理操作里的业务拒绝（重名、字段不合法、目标不存在）都是 400
            self._send_error_json(str(e), 400)
        except A.IKuaiError as e:
            self._send_error_json(str(e), 502)
        except Exception as e:                                  # noqa: BLE001
            self._send_error_json("%s: %s" % (type(e).__name__, e), 500)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._host_ok():
            return self._send_error_json("Host 不在白名单内", 403)
        # 登录/登出也纳入 CSRF 检查（中-1）：带 Origin 就必须同源；
        # 无 Origin 的 curl/脚本照旧放行（兼容取舍，登录本身有密码+限流）。
        if path in ("/api/login", "/api/logout") and not self._csrf_ok():
            return self._send_error_json("跨站请求被拒绝", 403)
        if path == "/api/login":
            return self._do_login()
        if path == "/api/logout":
            return self._do_logout()
        if not self._auth_ok():
            return self._deny()
        if not self._csrf_ok():
            return self._send_error_json("跨站请求被拒绝", 403)
        try:
            body = self._read_json_body() or {}
            if path == "/api/check":
                # auto=True 是页面 autocheck：后端从 settings 读豁免名单过滤，
                # 前端传什么名单都不算数。手动点击不带 auto，全部都查。
                names = body.get("containers") or []
                names = [str(n) for n in names if str(n).strip()] \
                    if isinstance(names, list) else []
                exclude = STORE.check_exclude() if body.get("auto") else None
                try:
                    job = MANAGER.create("check", names, check_exclude=exclude)
                except J.BusyError as e:
                    # update 在跑时检测跳过并明说（中-9），不把中间态
                    # 写进检测结论。autocheck 收到 409 静默即可。
                    if not body.get("auto"):
                        audit_add("job.check.create", "、".join(names) or "全部容器",
                                  str(e), ok=False,
                                  params={"containers": names},
                                  user=self._user())
                    raise ApiError(str(e), 409)
                if not body.get("auto"):
                    # 手动检测入审计；页面 autocheck（auto=True）不记，
                    # 否则每次开页面都刷一条，真正的手动操作反而被淹没。
                    audit_add("job.check.create", "、".join(names) or "全部容器",
                              "手动检测任务已创建", ok=True,
                              params={"containers": names, "job_id": job.id},
                              user=self._user())
                return self._send_json({"ok": True, "job_id": job.id})
            if path == "/api/update":
                names = body.get("containers") or ([body["container"]] if body.get("container") else [])
                names = [str(n) for n in names if str(n).strip()]
                if not names:
                    raise ApiError("请至少选择一个容器")
                if MANAGER.is_busy():
                    audit_add("job.update.create", "、".join(names),
                              "已有更新任务在执行，拒绝创建", ok=False,
                              params={"containers": names},
                              user=self._user())
                    raise ApiError("已有更新任务在执行，请等它跑完再试", 409)
                # 干跑开关随本次任务下发，**不再写全局 CFG** —— 否则用户手动勾
                # 一次干跑，此后所有定时任务都会静默变成空跑（界面还显示已完成）。
                dry = bool(body.get("dry_run")) if "dry_run" in body else None
                tag = (body.get("tag") or "").strip() or None
                try:
                    job = MANAGER.create("update", names, tag, dry=dry)
                except J.BusyError as e:
                    audit_add("job.update.create", "、".join(names), str(e),
                              ok=False,
                              params={"containers": names, "tag": tag,
                                      "dry_run": dry},
                              user=self._user())
                    raise ApiError(str(e), 409)
                audit_add("job.update.create", "、".join(names),
                          "手动更新任务已创建%s" % ("（演练）" if dry else ""),
                          ok=True,
                          params={"containers": names, "tag": tag,
                                  "dry_run": dry, "job_id": job.id},
                          user=self._user())
                return self._send_json({"ok": True, "job_id": job.id})
            # ---------- 管理台写操作（全部走审计）----------
            if path == "/api/containers/action":
                name = str(body.get("name") or "").strip()
                action = str(body.get("action") or "").strip().lower()
                if not name:
                    raise ApiError("缺少容器名")
                ok, detail = self._audited("container." + action, name, body,
                                           lambda ik: D.container_action(ik, name, action))
                return self._send_json({"ok": True, "data": {"ok": ok, "detail": detail}})

            if path == "/api/containers/create":
                form = body.get("form") if isinstance(body.get("form"), dict) else body
                payload = self._audited("container.create", str(form.get("name") or ""), form,
                                        lambda ik: D.container_create(ik, form))
                return self._send_json({"ok": True, "data": payload})

            if path == "/api/images/pull":
                repo = str(body.get("repo") or "").strip()
                tag = str(body.get("tag") or "latest").strip() or "latest"
                if not repo:
                    raise ApiError("缺少镜像名")
                res = self._audited("image.pull", "%s:%s" % (repo, tag), body,
                                    lambda ik: self._pull_image(ik, repo, tag))
                return self._send_json({"ok": True, "data": res})

            if path == "/api/images/delete":
                repo = str(body.get("repo") or "").strip()
                tag = str(body.get("tag") or "").strip() or "latest"
                if not repo:
                    raise ApiError("缺少镜像名")
                ok, detail = self._audited("image.delete", "%s:%s" % (repo, tag), body,
                                           lambda ik: D.image_delete(ik, repo, tag))
                if not ok:
                    # 占用保护/回读不符都走 409：前端原样展示 detail
                    raise ApiError(detail, 409)
                return self._send_json({"ok": True, "data": {"detail": detail}})

            if path == "/api/networks":
                action = str(body.get("action") or "add").strip().lower()
                if action == "add":
                    net = self._audited("network.add", str(body.get("name") or ""), body,
                                        lambda ik: D.network_add(ik, body))
                    return self._send_json({"ok": True, "data": net})
                if action == "delete":
                    nid = str(body.get("id") or "").strip()
                    if not nid:
                        raise ApiError("缺少网络 id")
                    gone = self._audited("network.delete", nid, body,
                                         lambda ik: D.network_delete(ik, nid))
                    if not gone:
                        raise ApiError("爱快回了成功，但网络仍在 —— 请到爱快后台确认", 409)
                    return self._send_json({"ok": True, "data": {"ok": True}})
                raise ApiError("未知操作 %s" % action)

            if path == "/api/compose/action":
                cid = str(body.get("id") or "").strip()
                action = str(body.get("action") or "").strip().lower()
                if not cid:
                    raise ApiError("缺少编排项目 id")
                ok, detail = self._audited("compose." + action, cid, body,
                                           lambda ik: D.compose_action(ik, cid, action))
                return self._send_json({"ok": True, "data": {"ok": ok, "detail": detail}})

            if path == "/api/compose/create":
                form = body.get("form") if isinstance(body.get("form"), dict) else body
                target = str(form.get("tagname") or form.get("name") or "")
                item = self._audited("compose.create", target,
                                     {"tagname": target, "content_len": len(str(form.get("content") or ""))},
                                     lambda ik: D.compose_create(ik, form))
                return self._send_json({"ok": True, "data": item})

            if path == "/api/server/mirrors":
                mirrors = body.get("mirrors")
                if not isinstance(mirrors, list):
                    raise ApiError("mirrors 必须是数组")
                saved = self._audited("server.mirrors", "mirrors", {"mirrors": mirrors},
                                      lambda ik: D.save_mirrors(ik, mirrors))
                return self._send_json({"ok": True, "data": {"mirrors": saved}})

            if path == "/api/server/action":
                action = str(body.get("action") or "").strip().lower()
                ok, detail = self._audited("server." + action, "docker-service", body,
                                           lambda ik: D.service_action(ik, action))
                return self._send_json({"ok": True, "data": {"ok": ok, "detail": detail}})

            if path == "/api/alerts/clear":
                # 清除意图/IPAM 标记（人工确认已处理后）。只动本地标记
                # 文件，不碰爱快；记审计留痕。
                kind = str(body.get("kind") or "").strip()
                mid = str(body.get("id") or "").strip()
                if kind == "intent":
                    n = MANAGER.intent_clear(intent_id=mid)
                elif kind == "ipam":
                    n = MANAGER.ipam_clear(mark_id=mid)
                else:
                    raise ApiError("kind 只能是 intent 或 ipam")
                audit_add("alerts.clear", "%s:%s" % (kind, mid),
                          "清除 %d 条" % n, ok=True, params=body,
                          user=self._user())
                return self._send_json({"ok": True,
                                        "data": {"cleared": n,
                                                 "alerts": MANAGER.alerts()}})
            if path == "/api/settings":
                changes = {}
                try:
                    if body.get("pull_timeout") is not None:
                        CFG["pull_timeout"] = STORE.set_pull_timeout(
                            body.get("pull_timeout"))
                        changes["pull_timeout"] = CFG["pull_timeout"]
                    if body.get("notify_mode") is not None:
                        try:
                            STORE.set_notify_mode(body.get("notify_mode"))
                        except ValueError as e:
                            raise ApiError(str(e))
                        changes["notify_mode"] = body.get("notify_mode")
                    if body.get("check_exclude") is not None:
                        ce = body.get("check_exclude")
                        try:
                            if isinstance(ce, dict):
                                STORE.set_check_excluded(
                                    ce.get("name"), bool(ce.get("excluded")))
                            elif isinstance(ce, list):
                                STORE.set_check_exclude(ce)
                            else:
                                raise ApiError("check_exclude 格式不对")
                        except ValueError as e:
                            raise ApiError(str(e))
                        changes["check_exclude"] = ce
                except ApiError as e:
                    audit_add("settings.update", "settings", str(e),
                              ok=False, params={"applied": changes},
                              user=self._user())
                    raise
                if changes:
                    audit_add("settings.update", "settings",
                              "设置变更：" + "、".join(sorted(changes)),
                              ok=True, params=changes, user=self._user())
                return self._send_json({"ok": True, "data": self._schedules_view()})
            if path == "/api/schedules":
                return self._send_json({"ok": True, "data": self._schedule_action(body)})
            self._send_error_json("未知接口 %s" % path, 404)
        except ApiError as e:
            self._send_error_json(e.message, e.status)
        except D.OpError as e:
            self._send_error_json(str(e), 400)
        except A.IKuaiError as e:
            self._send_error_json(str(e), 502)
        except Exception as e:                                  # noqa: BLE001
            self._send_error_json("%s: %s" % (type(e).__name__, e), 500)

    def _pull_image(self, ik, repo, tag):
        """手动拉镜像：docker_ops.image_pull 若支持 registries 参数，
        就把 resolve_registries 的结果传进去（tag 预检与检测同源）；
        不支持时保持旧调用兼容。"""
        try:
            params = inspect.signature(D.image_pull).parameters
        except (TypeError, ValueError):
            params = {}
        accepts = "registries" in params or any(
            prm.kind == inspect.Parameter.VAR_KEYWORD
            for prm in params.values())
        if not accepts:
            return D.image_pull(ik, repo, tag)
        try:
            registries = A.resolve_registries(ik, CFG)
        except Exception:                                   # noqa: BLE001
            registries = list(CFG.get("registries") or [])
        return D.image_pull(ik, repo, tag, registries=registries)

    # -- 设置与定时任务 ---------------------------------------------
    def _schedules_view(self):
        data = STORE.public()
        data["busy"] = MANAGER.is_busy()
        data["server_time"] = time.time()
        # 通知渠道只给「配了哪些」，完整 URL / token 一律不下发（里面常带密钥）
        data["notify_channels"] = N.channels()
        data["notify_configured"] = bool(data["notify_channels"])
        return data

    def _schedule_action(self, body):
        action = str(body.get("action") or "save").lower()
        sid = str(body.get("id") or "")
        if action == "run":
            return self._run_schedule_now(sid)   # 审计在 _run_schedule_now 内
        try:
            return self._schedule_action_inner(action, sid, body)
        except ApiError as e:
            audit_add("schedule." + action, sid, str(e), ok=False,
                      params={"id": sid}, user=self._user())
            raise

    def _schedule_action_inner(self, action, sid, body):
        if action == "save":
            item = body.get("item")
            if not isinstance(item, dict):
                raise ApiError("缺少任务内容")
            targets = [str(t).strip() for t in (item.get("targets") or []) if str(t).strip()]
            if item.get("mode") == "update" and not targets:
                raise ApiError("「自动更新」必须至少选择一个目标容器")
            if item.get("mode") == "check" and not targets:
                # 仅检测不选容器 = 检测全部，这是最常用的用法
                item["targets"] = []
            else:
                item["targets"] = targets
            try:
                saved = STORE.save_schedule(item)
            except ValueError as e:
                raise ApiError(str(e))
            saved = saved if isinstance(saved, dict) else item
            audit_add("schedule.save",
                      str(saved.get("id") or sid or saved.get("name") or ""),
                      "定时任务已保存：%s" % (saved.get("name") or ""),
                      ok=True,
                      params={"id": saved.get("id"), "name": saved.get("name"),
                              "mode": saved.get("mode"),
                              "targets": saved.get("targets"),
                              "tag": saved.get("tag"),
                              "enabled": saved.get("enabled")},
                      user=self._user())
        elif action == "delete":
            if not STORE.delete_schedule(sid):
                raise ApiError("任务不存在", 404)
            audit_add("schedule.delete", sid, "定时任务已删除", ok=True,
                      params={"id": sid}, user=self._user())
        elif action == "toggle":
            if not STORE.toggle_schedule(sid, bool(body.get("enabled"))):
                raise ApiError("任务不存在", 404)
            audit_add("schedule.toggle", sid,
                      "定时任务已%s" % ("启用" if body.get("enabled") else "停用"),
                      ok=True,
                      params={"id": sid, "enabled": bool(body.get("enabled"))},
                      user=self._user())
        else:
            raise ApiError("未知操作 %s" % action)
        return self._schedules_view()

    def _run_schedule_now(self, sid):
        """按定时任务的配置立即跑一次，不影响它原有的排期。"""
        try:
            return self._run_schedule_now_inner(sid)
        except ApiError as e:
            audit_add("schedule.run", sid, str(e), ok=False,
                      params={"id": sid}, user=self._user())
            raise

    def _run_schedule_now_inner(self, sid):
        item = STORE.get_schedule(sid)
        if not item:
            raise ApiError("任务不存在", 404)
        if MANAGER.is_busy():
            raise ApiError("已有任务在执行，请等它跑完再试", 409)
        if item["mode"] == "update" and not item["targets"]:
            raise ApiError("这条任务没有选择目标容器")
        # 「立即执行」是用户当场点的，口径同手动：检测不套豁免名单
        # （auto=True 只保留给更新的 digest 比对语义）。
        try:
            job = MANAGER.create(item["mode"], item["targets"],
                                 item.get("tag") or None,
                                 auto=True, schedule_id=sid, check_exclude=None)
        except J.BusyError as e:
            raise ApiError(str(e), 409)
        STORE.mark_run(sid, job.id)
        audit_add("schedule.run", sid,
                  "定时任务立即执行：%s" % (item.get("name") or sid),
                  ok=True,
                  params={"id": sid, "mode": item.get("mode"),
                          "targets": item.get("targets"), "job_id": job.id},
                  user=self._user())
        view = self._schedules_view()
        view["job_id"] = job.id
        return view

    # -- 业务 ------------------------------------------------------
    def _public_config(self):
        """给前端看的配置，凭据一律不下发"""
        return {
            "router_url": CFG["router"]["url"],
            "username": CFG["router"]["username"],
            "password_set": bool(CFG["router"]["password"]),
            "registries": CFG["registries"],
            "dry_run": bool(CFG.get("dry_run")),
            "pull_timeout": CFG.get("pull_timeout"),
            "version": VERSION,
            # 前端据此决定要不要显示「退出登录」按钮
            "auth_enabled": auth_enabled(),
        }

    def _overview(self):
        def work(ik):
            containers = A.get_containers(ik)
            local = A.LocalImages(A.get_local_images(ik))
            for c in containers:
                img = local.find_for(c)
                pulled, src = local.pulled_at(img)
                c["local_pulled"] = pulled
                c["local_pulled_src"] = src
                c["repo"] = A.repo_of(c.get("image"))
                c["tag"] = A.split_image(c.get("image"))[2]
            try:
                srv = A.get_server(ik)
            except A.IKuaiError:
                srv = {}
            # 爱快自己配置的镜像加速源：这才是真正决定下载速度的地方，
            # 也是上游版本检测实际使用的源（本工具不再自配一套）。
            try:
                mirrors = A.get_mirrors(ik)
            except Exception:                               # noqa: BLE001
                mirrors = []
            return {"containers": containers, "images_count": len(local),
                    "server": srv, "mirrors": mirrors}
        data = with_client(work)
        data["config"] = self._public_config()
        # 必须走 history_brief：前端 renderHistory 用 log_count 判断「日志」按钮能不能点。
        # 早期这里直接塞 MANAGER.history[:10] 原始记录，没有 log_count，于是每次
        # 首屏 / 自动刷新之后历史列表里的日志按钮全是灰的，非要点一次「刷新」
        # 走 /api/history 才恢复。顺带把 10 条完整日志从 overview 里去掉 ——
        # 实测 overview 59KB 里有 44KB 是历史日志，每 60 秒白传一遍。
        data["history"] = [history_brief(h) for h in MANAGER.history[:10]]
        data["check"] = MANAGER.last_check()      # 上次检测结果，页面刷新后仍能显示上游状态
        # 未完成意图 / IPAM 标记 / 启动对账结论（高-3/中-8）：概览持续提示，
        # 人工确认处理后经 /api/alerts/clear 清除。snapshot 不下发（含 env）。
        data["alerts"] = MANAGER.alerts()
        data["settings"] = self._schedules_view()  # 下载超时 + 定时任务
        return data

    # -- SSE -------------------------------------------------------
    def _stream_job(self, job):
        # SSE 是长连接：禁用 Handler.timeout 的 socket 读超时，
        # 否则 30 秒无事件就会被掐断。闲置上限由下面循环自带
        # （约 10 分钟无事件收尾），keep-alive 每 10 秒发一次。
        try:
            self.connection.settimeout(None)
        except OSError:
            pass
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def write(payload):
            self.wfile.write(payload)
            self.wfile.flush()

        try:
            write(("event: snapshot\ndata: %s\n\n"
                   % json.dumps(job.snapshot(), ensure_ascii=False)).encode("utf-8"))
            idx = 0
            idle = 0
            while True:
                events, finished = job.wait_events(idx, timeout=10)
                for ev in events:
                    write(("event: %s\ndata: %s\n\n"
                           % (ev.get("type", "message"),
                              json.dumps(ev, ensure_ascii=False))).encode("utf-8"))
                    idx += 1
                if not events:
                    idle += 1
                    write(b": keep-alive\n\n")
                else:
                    idle = 0
                if finished and idx >= len(job.events):
                    break
                if idle > 60:                       # 超过 10 分钟无事件则收尾
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            try:
                self.wfile.flush()
            except Exception:
                pass


MAX_CONCURRENT_REQUESTS = 32       # 最大并发连接（env WEB_MAX_CONCURRENT 可调）


class LimitedThreadingHTTPServer(ThreadingHTTPServer):
    """带并发上限的 ThreadingHTTPServer（中-17）。

    超限不排队：直接回 503 + Retry-After 并关连接 —— 排队只会让
    慢速连接把队列也占满，503 至少让客户端/反代立刻知道要退避。
    SSE 长连接同样占一个名额（自带约 10 分钟闲置上限），32 对
    单用户管理台绰绰有余。
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, handler_class):
        try:
            limit = int(os.environ.get("WEB_MAX_CONCURRENT") or 0)
        except ValueError:
            limit = 0
        self._slots = threading.BoundedSemaphore(
            limit if limit > 0 else MAX_CONCURRENT_REQUESTS)
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                # 先非阻塞排空已到达的请求数据：直接 close 带未读数据
                # 的 socket 会发 RST，客户端可能把 503 一并丢弃。
                request.setblocking(False)
                try:
                    for _ in range(16):
                        if not request.recv(4096):
                            break
                except OSError:
                    pass
                request.settimeout(5)
                body = json.dumps(
                    {"ok": False, "error": "服务器繁忙（并发连接已达上限），请稍后重试"},
                    ensure_ascii=False).encode("utf-8")
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Retry-After: 5\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii")
                    + b"\r\n\r\n" + body)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # 慢速连接被 socket 超时掐断、客户端中途断开都是预期内的，
        # 不刷 traceback；其余异常照常上报。
        exc = sys.exc_info()[1]
        if isinstance(exc, (TimeoutError, ConnectionResetError,
                            BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def with_client(fn):
    """每个请求独立建会话（爱快会话不长期有效，避免复用过期 cookie）"""
    ctx = A.Ctx(logger=lambda m, level="info": None, verbose=False)
    ik = A.IKuai(CFG, ctx)
    ik.login()
    return fn(ik)


def main():
    port = int(os.environ.get("WEB_PORT") or 8088)
    bind = os.environ.get("WEB_HOST") or "0.0.0.0"
    print("=" * 62, flush=True)
    print("爱快 Docker 容器更新器 v%s" % VERSION, flush=True)
    print("  监听        http://%s:%d" % (bind, port), flush=True)
    print("  爱快地址    %s" % (CFG["router"]["url"] or "(未配置 IKUAI_URL)"), flush=True)
    print("  登录账号    %s" % (CFG["router"]["username"] or "(未配置 IKUAI_USER)"), flush=True)
    print("  登录密码    %s" % ("已配置(******)" if CFG["router"]["password"] else "(未配置)"), flush=True)
    print("  加速源兜底  %s" % ", ".join(CFG["registries"]), flush=True)
    print("              （上游检测优先用爱快 Docker 服务设置里配的加速源）", flush=True)
    print("  下载超时    %d 秒（可在页面上调整）" % CFG["pull_timeout"], flush=True)
    print("  定时任务    %d 条" % len(STORE.schedules()), flush=True)
    print("  演练模式    %s" % ("开启" if CFG.get("dry_run") else "关闭"), flush=True)
    print("  访问认证    %s" % ("登录页（账号 %s）" % (_auth_user() or "(未设置 AUTH_USER)")
                              if auth_enabled() else "关闭"), flush=True)
    print("=" * 62, flush=True)
    for _warn in auth_warnings():
        print(_warn, flush=True)
    if not CFG["router"]["url"]:
        print("⚠ 未配置 IKUAI_URL，页面能打开但无法读取容器", flush=True)

    SCHEDULER.start()                              # 定时任务从这一刻开始计时
    # 启动对账（高-3）：上次进程若在更新/搬运半途被杀，intents.json 里
    # 留有未完成意图。后台线程对账：消失的按快照重建，其余只提示
    # （概览 alerts 持续展示），不阻塞端口监听。
    if MANAGER.intents() and CFG["router"]["url"]:
        def _reconcile():
            try:
                notes = with_client(
                    lambda ik: MANAGER.reconcile(
                        ik, log=lambda m: print("[对账] %s" % m, flush=True)))
                if not notes:
                    print("[对账] 未完成意图已全部收尾", flush=True)
            except Exception as e:                          # noqa: BLE001
                print("[对账] 失败（%s），意图保留，概览会持续提示" % e,
                      flush=True)
        threading.Thread(target=_reconcile, daemon=True,
                         name="ikuai-reconcile").start()
    for it in STORE.schedules():
        if it.get("enabled"):
            print("  ⏱ %s → %s" % (it["name"], S.describe_frequency(it)), flush=True)

    srv = LimitedThreadingHTTPServer((bind, port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
