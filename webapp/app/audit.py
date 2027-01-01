#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""操作审计：谁在什么时候对哪个容器/镜像/网络做了什么。

为什么要单独记一份：更新流程有 history.json，但「删了个容器」「停了个服务」
这类一次性动作以前只留在 docker logs 里，出事之后没人翻得到。管理台把这些
动作都落盘成一行，事后能回答「昨天谁把 clash 停了」。

落盘在 ``/data/audit.json``，最多保留 ``AUDIT_LIMIT`` 条（越新越靠前）。
审计记录绝不能成为第二份凭据副本：params、detail、target、user、action
入库前全部脱敏（敏感键、env 各种形态、URL 里的凭据与敏感 query 参数）。
文件以 0600 原子落盘；文件损坏时先隔离备份再回退空表，不静默覆盖。
"""

import json
import os
import re
import sys
import tempfile
import threading
import time

AUDIT_LIMIT = 300
# 敏感键名（子串匹配，宁可多打码）：auth/authorization/credential/pwd/
# session/bearer/private 等都算 —— 审计里少看一个字段无所谓，漏一个凭据不行。
_SECRET_KEY = re.compile(
    r"(pass|passwd|password|pwd|token|secret|key|cookie|auth|credential|"
    r"session|bearer|private|signature|cert)", re.I)
# env 形态的键名：值里十有八九带 token，整表打码、只留键名。
_ENV_KEYS = ("env", "envs", "environment", "environment_variables",
             "environmentvariables")
# 超过这个深度不再展开，直接给打码占位 —— 绝不原样返回深层内容。
_MAX_DEPTH = 100
_MASK = "***"

# URL 里的 userinfo：scheme://user:pass@host → scheme://user:***@host；
# 没有冒号的 userinfo 整个打码（它本身可能就是 token）。
_URL_USERINFO = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s\"'<>]+)@")
# query / 表单里的敏感参数：?token=xxx&password=yyy → 值打码，其余参数保留。
_SENSITIVE_PARAM = re.compile(
    r"([?&#;](?:[^=&#;\s\"'<>]*?(?:pass|passwd|password|pwd|token|secret|"
    r"key|cookie|auth|credential|session|bearer|private|signature|sig)"
    r"[^=&#;\s\"'<>]*)=)[^&#;\s\"'<>]*", re.I)
# 自由文本里的 Bearer 凭据与 key=value / key: value 形态。
_BEARER = re.compile(r"(Bearer\s+)[^\s\"'<>]+", re.I)
_TEXT_ASSIGN = re.compile(
    r"((?:pass|passwd|password|pwd|token|secret|api[_-]?key|cookie|auth|"
    r"authorization|credential|session|bearer|private[_-]?key)"
    r"[a-z0-9_-]*\s*[:=]\s*)[^\s,;&\"'<>]+", re.I)


def _say(message):
    try:
        sys.stderr.write("[idocker:audit] %s\n" % message)
        sys.stderr.flush()
    except Exception:                                         # noqa: BLE001
        pass


def mask_text(text):
    """脱敏自由文本：URL 凭据、敏感 query 参数、Bearer、key=value。"""
    s = str(text or "")

    def _userinfo(m):
        info = m.group(2)
        if ":" in info:
            return "%s%s:%s@" % (m.group(1), info.split(":", 1)[0], _MASK)
        return "%s%s@" % (m.group(1), _MASK)

    s = _URL_USERINFO.sub(_userinfo, s)
    s = _SENSITIVE_PARAM.sub(lambda m: m.group(1) + _MASK, s)
    s = _BEARER.sub(lambda m: m.group(1) + _MASK, s)
    s = _TEXT_ASSIGN.sub(lambda m: m.group(1) + _MASK, s)
    return s


def _mask_env_str(value):
    """env 字符串："A=1,B=2" / 换行 / 分号分隔 → 保留键名、值全打码。"""
    parts = re.split(r"([,\n;])", value)
    out = []
    for part in parts:
        if part in (",", "\n", ";"):
            out.append(part)
        elif "=" in part:
            out.append(part.split("=", 1)[0] + "=" + _MASK)
        elif part.strip():
            # 没有等号的裸值可能是整段凭据，不留
            out.append(_MASK)
        else:
            out.append(part)
    return "".join(out)


def _mask_env(value, depth, seen):
    """env 的 str/list/dict 形态全部打码，保留键名。"""
    if isinstance(value, str):
        return _mask_env_str(value)
    if isinstance(value, dict):
        return {k: _MASK for k in value}
    if isinstance(value, (list, tuple)):
        if id(value) in seen or depth > _MAX_DEPTH:
            return _MASK
        seen.add(id(value))
        try:
            out = []
            for item in value:
                if isinstance(item, str):
                    out.append(_mask_env_str(item) if "=" in item
                               else (item if item.strip() and
                                     re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",
                                                  item.strip()) else _MASK))
                elif isinstance(item, dict):
                    # [{"name": "A", "value": "1"}]：只留 name/key 字段
                    out.append({k: (mask_text(v) if str(k).lower() in
                                    ("name", "key") and isinstance(v, str)
                                    else _MASK)
                                for k, v in item.items()})
                else:
                    out.append(_MASK)
            return out
        finally:
            seen.discard(id(value))
    return _MASK


def mask_params(obj, depth=0, _seen=None):
    """把疑似凭据的字段打码 —— 审计记录不该成为第二份密码本。

    嵌套深度不限：循环引用用路径上的 seen 集拦截，超过深度上限返回
    打码占位，任何情况下都不原样返回深层内容。
    """
    if depth > _MAX_DEPTH:
        return _MASK
    if _seen is None:
        _seen = set()
    if isinstance(obj, dict):
        if id(obj) in _seen:
            return _MASK
        _seen.add(id(obj))
        try:
            out = {}
            for k, v in obj.items():
                key = mask_text(k) if isinstance(k, str) else k
                if _SECRET_KEY.search(str(k)):
                    out[key] = _MASK
                elif str(k).strip().lower() in _ENV_KEYS:
                    out[key] = _mask_env(v, depth + 1, _seen)
                else:
                    out[key] = mask_params(v, depth + 1, _seen)
            return out
        finally:
            _seen.discard(id(obj))
    if isinstance(obj, (list, tuple, set, frozenset)):
        if id(obj) in _seen:
            return _MASK
        _seen.add(id(obj))
        try:
            return [mask_params(x, depth + 1, _seen) for x in obj]
        finally:
            _seen.discard(id(obj))
    if isinstance(obj, str):
        return mask_text(obj)
    if isinstance(obj, (bytes, bytearray)):
        return _MASK
    return obj


def _quarantine(path, reason):
    """损坏文件隔离备份：改名 .corrupt-<时间戳>，不静默覆盖原文件。"""
    stamp = time.strftime("%Y%m%d%H%M%S")
    dest = "%s.corrupt-%s" % (path, stamp)
    n = 1
    while os.path.exists(dest):
        dest = "%s.corrupt-%s-%d" % (path, stamp, n)
        n += 1
    try:
        os.replace(path, dest)
        _say("审计文件损坏（%s），已隔离备份为 %s，回退空表"
             % (mask_text(reason), dest))
        return dest
    except Exception as e:                                    # noqa: BLE001
        _say("审计文件损坏（%s）且隔离备份失败（%s），回退空表"
             % (mask_text(reason), mask_text(e)))
        return ""


def _atomic_write_json(path, payload):
    """0600 + fsync + 不可预测 tmp 名（mkstemp 同目录）原子落盘。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=".%s." % os.path.basename(path),
                               suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
        try:
            os.chmod(path, 0o600)
        except Exception:                                     # noqa: BLE001
            pass
        try:                      # 目录 fsync：rename 本身也要落盘
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except Exception:                                     # noqa: BLE001
            pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:                                 # noqa: BLE001
                pass


class Audit(object):
    def __init__(self, path, limit=AUDIT_LIMIT):
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return []
        except Exception as e:                                # noqa: BLE001
            _quarantine(self.path, e)
            return []
        if not isinstance(data, list):
            _quarantine(self.path, "顶层不是列表")
            return []
        # 旧版本写下的行可能没脱敏干净，读出来再过一遍，add 回写时一并洗掉
        return [mask_params(row) if isinstance(row, dict) else row
                for row in data]

    def add(self, action, target="", detail="", ok=True, params=None, user=""):
        row = {
            "ts": time.time(),
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "action": mask_text(action),
            "target": mask_text(target),
            "detail": mask_text(detail)[:300],
            "ok": bool(ok),
            "params": mask_params(params or {}),
            "user": mask_text(user or ""),
        }
        with self._lock:
            rows = self._load()
            rows.insert(0, row)
            del rows[self.limit:]
            try:
                _atomic_write_json(self.path, rows)
            except Exception as e:                            # noqa: BLE001
                # 写盘失败不能静默：docker logs 里必须能看到审计丢了
                _say("审计写入失败（%s）：%s" % (self.path, mask_text(e)))
        return row

    def recent(self, limit=50):
        with self._lock:
            return self._load()[:limit]
