#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
任务引擎：把容器更新过程拆成六个可视化步骤，逐步发出事件，
前端通过 SSE 订阅，实时渲染「执行流程图 + 日志终端」。
"""

import json
import os
import sys
import tempfile
import threading
import time
import uuid
from concurrent import futures

import ikuai_api as A

# 持久化（history.json / state.json / last_check.json）统一用这把锁保护。
# 这三处都是「读整个文件 → 改 → 整个写回」，而 check 任务与 update 任务可以
# 并发跑（多个标签页、自动检测与手动点击重叠），没有锁就会互相覆盖、静默丢记录。
# 注意：写盘本身用临时文件 + os.replace 保证原子性，但不能防住「读-改-写」整段
# 竞态，所以必须在整段上加锁。
_persist_lock = threading.RLock()


def _warn(message):
    """写盘等非致命错误不再静默吞掉 —— 至少要能在 docker logs 里看到。"""
    try:
        sys.stderr.write("[idocker] %s\n" % message)
        sys.stderr.flush()
    except Exception:                                         # noqa: BLE001
        pass


def _quarantine_corrupt(path, reason):
    """损坏的数据文件隔离备份：改名 .corrupt-<时间戳> 再回退默认。

    history/state/last_check/intents/ipam 解析失败时旧代码直接回退空表，
    下一次写入就把原文件覆盖了 —— 连手工抢救的机会都没有。先隔离再回退。
    调用方须持有 _persist_lock（或处于单线程初始化阶段）。
    """
    stamp = time.strftime("%Y%m%d%H%M%S")
    dest = "%s.corrupt-%s" % (path, stamp)
    n = 1
    while os.path.exists(dest):
        dest = "%s.corrupt-%s-%d" % (path, stamp, n)
        n += 1
    try:
        os.replace(path, dest)
        _warn("数据文件损坏（%s：%s），已隔离备份为 %s，回退默认"
              % (path, reason, dest))
        return dest
    except Exception as e:                                    # noqa: BLE001
        _warn("数据文件损坏（%s：%s）且隔离备份失败（%s），回退默认"
              % (path, reason, e))
        return ""


def _load_json(path, expect):
    """读 JSON 数据文件。文件不存在返回 None；损坏则隔离备份后返回 None。

    ``expect`` 是期望的顶层类型（list/dict），类型不对同样按损坏处理。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:                                    # noqa: BLE001
        _quarantine_corrupt(path, e)
        return None
    if not isinstance(raw, expect):
        _quarantine_corrupt(path, "顶层不是 %s" % expect.__name__)
        return None
    return raw

# 更新流程的六个步骤（前端按这个顺序画流程图）
UPDATE_STEPS = [
    ("login",    "登录爱快",     "建立会话，获取 sess_key"),
    ("inspect",  "读取容器配置", "回读挂载、固定 IP、环境变量"),
    ("pull",     "拉取新镜像",   "触发镜像库下载"),
    ("download", "等待下载完成", "轮询本地镜像确认落地"),
    ("update",   "就地更新容器", "docker_container.update"),
    ("verify",   "验证运行状态", "回查容器是否正常启动"),
]

CHECK_STEPS = [
    ("login", "登录爱快",     "建立会话"),
    ("read",  "读取容器清单", "获取容器与本地镜像"),
    ("query", "查询上游版本", "比对镜像 digest"),
]

HISTORY_LIMIT = 60


def container_exists(ik, name):
    return any(c.get("name") == name for c in A.get_containers(ik))


def _declared_tag(container):
    """容器自己声明的 tag；image 不带 tag 时返回 None（无法据此判定）。"""
    img = str((container or {}).get("image") or "")
    if ":" not in img.rsplit("/", 1)[-1]:
        return None
    return A.split_image(img)[2]


def _restore_state(ik, name, payload):
    """回读容器并判定是否真的恢复。返回 (状态, 容器或None, 说明)。

    状态：ok=存在且状态/tag 与快照一致；gone=不存在；bad=存在但异常
    （卡 Created、已退出、声明 tag 不对）。「存在」本身不算恢复 ——
    IPAM 幽灵的典型形态就是容器卡在 Created，报「服务已恢复」是假话。
    """
    live = {c.get("name"): c for c in A.get_containers(ik)}.get(name)
    if not live:
        return "gone", None, "容器不存在"
    want_tag = A.split_image(payload.get("image") or "")[2]
    declared = _declared_tag(live)
    if declared is not None and declared != want_tag:
        return "bad", live, "容器声明的是 %s，不是快照的 %s" % (declared, want_tag)
    if str(payload.get("enabled") or "yes") == "no":
        return "ok", live, live.get("status") or live.get("state") or "已停止"
    if live.get("state") != "running":
        return "bad", live, "容器状态 %s（%s），没有跑起来" % (
            live.get("state") or "未知", live.get("status") or "无状态文案")
    return "ok", live, live.get("status") or "running"


def restore_container(ik, job, payload, tries=3, gap=5, poll=1):
    """容器在改镜像途中消失时，用更新前的快照把它重建回来。

    爱快的 ``docker_container update`` 是**先删后建**：建失败时既不回滚也不报错
    （返回空 body 就算成功）。线上真踩过 —— vaultwarden 1.37.4 → 1.37.5 那次，
    容器整只没了，搬运流程只能报一句「更新后查不到容器」。

    所以每次改镜像之后都必须确认容器还在**且真的恢复了**：state=running
    且声明 tag 与快照一致才算数。存在但卡 Created / 已退出 / tag 不对，
    单独报错并提示查日志与 IPAM，绝不报「服务已恢复」。
    固定 IP 在删除后还会被占几秒（爱快 release 有延迟），所以退避重试几次，
    而不是一次失败就放弃。返回 True 表示容器已确认恢复。
    """
    name = payload.get("name")
    # IPAM 持久标记（中-8）：消失/卡 Created 是孤儿端点的产生时刻，只在当次
    # 日志里 warn 一行，重启后就没人记得了。经 job.manager 落盘（测试桩没有
    # manager 时跳过），概览会一直提示到人工清除为止。
    _mgr = getattr(job, "manager", None)
    state, _live, why = _restore_state(ik, name, payload)
    if state == "ok":
        job.log("ℹ %s 还在（未消失），状态与 tag 正常（%s），无需重建"
                % (name, why))
        return True
    if state == "bad":
        if _mgr is not None and payload.get("ipaddr"):
            _mgr.ipam_mark(name, "created_fixed_ip",
                           network=payload.get("interface") or "",
                           ip=payload.get("ipaddr") or "",
                           context="重建核对时状态异常：%s" % why)
        job.log("❌ %s 还在，但状态异常：%s。没有重复新建（同名容器已存在），"
                "请到爱快后台看容器日志；若卡在 Created 且配了固定 IP，"
                "多半是 IPAM 残留占用（见 docs/ipam-endpoint-ghost.md），"
                "可能要重启路由器或换 IP 才能清掉" % (name, why), level="error")
        return False
    p = {k: v for k, v in payload.items() if k != "id"}   # add 不需要旧 id
    if _mgr is not None:
        _mgr.ipam_mark(name, "disappeared",
                       network=payload.get("interface") or "",
                       ip=payload.get("ipaddr") or "",
                       context="update 先删后建失败，容器消失后按快照重建；"
                               "固定 IP 的孤儿端点可能已产生，下次重启路由器后"
                               "确认它是否 Up")
    job.log("⚠ %s 在改镜像时消失了（爱快删掉后没建回来）→ 正在用更新前的快照重建"
            % name, level="warn")
    last_why = why
    for attempt in range(1, tries + 1):
        try:
            ik.call("docker_container", "add", dict(p))
        except Exception as e:                              # noqa: BLE001
            job.log("  第 %d 次重建请求失败：%s" % (attempt, e), level="debug")
        for _ in range(8):
            time.sleep(poll)
            state, _live, why = _restore_state(ik, name, payload)
            last_why = why
            if state == "ok":
                job.log("✅ 已用快照把 %s 重建回来（%s），状态 %s，服务已恢复"
                        % (name, p.get("image"), why), level="warn")
                return True
            if state == "bad":
                # 容器建出来了但没跑起来：继续轮询等它起来，超时再如实报
                continue
        if state == "bad":
            job.log("❌ %s 已重建但状态异常：%s。容器存在却没跑起来，"
                    "请到爱快后台看容器日志；卡 Created + 固定 IP 多半是 "
                    "IPAM 残留占用（见 docs/ipam-endpoint-ghost.md）"
                    % (name, last_why), level="error")
            return False
        time.sleep(gap)
    job.log("❌ 重建 %s 也失败了，容器现在**不存在**。请在爱快后台手动新建："
            "镜像 %s ／ 挂载 %s ／ IP %s ／ 自启 %s"
            % (name, p.get("image"), p.get("mounts") or "无",
               p.get("ipaddr") or "自动", "开" if p.get("auto_start") else "关"),
            level="error")
    return False


# 每条历史保留多少行日志。日志是「事后唯一能还原现场的东西」——
# 只存成功/失败，过几天回头看完全不知道当时发生了什么。
LOG_KEEP = 500

# 版本检测的并发路数。检测是「每个镜像各走一条加速源回退链」的纯 HTTP 查询，
# 彼此不依赖，串行跑纯属浪费：实测 7 个镜像串行要 118 秒（大半耗在坏源超时上），
# 4 路并发后总耗时接近「最慢那一个」。爱快本体的接口仍由 IKuai 自带的锁串行，
# 所以这里加并发不会把路由器打满。
CHECK_WORKERS = 4


class BusyError(Exception):
    """已有更新任务在执行时抛出。"""


class Job(object):
    def __init__(self, kind, targets, tag=None, auto=False, schedule_id="", dry=None,
                 check_exclude=None):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind                    # 'update' | 'check'
        self.targets = list(targets)
        self.tag = tag
        # auto=True 表示这次是定时任务触发的：更新前先比对上游 digest，
        # 上游没变就直接跳过，不拉取、不重启容器。手动点击更新时 auto=False，
        # 用户意图是「现在就更新」，就按原样走完整流程。
        self.auto = bool(auto)
        # 干跑开关**跟着任务走**，绝不写全局配置。dry 为 None 时（定时任务 /
        # 不带该字段的请求）回退到环境变量 DRY_RUN 的默认值。早期版本把
        # 手动请求里的 dry_run 写进全局 CFG，导致用户勾一次干跑后，此后所有
        # 定时任务都静默变成空跑 —— 界面上还显示「已完成」，没有任何提示。
        self.dry = None if dry is None else bool(dry)
        # 检测豁免名单快照：只有自动检测（页面 autocheck / 定时「只检测」）才传，
        # 名单由后端从 settings 读，**不接受前端传名单**。手动检测传 None = 全查。
        self.check_exclude = [str(n) for n in (check_exclude or []) if str(n).strip()]
        self.schedule_id = schedule_id or ""
        self.schedule_ids = [self.schedule_id] if self.schedule_id else []
        self.manager = None          # JobManager.create 时回填（意图/IPAM 落盘用）
        self.created = time.time()
        self.finished = False
        self.ok = None
        self.final_message = ""
        self.events = []
        self._cond = threading.Condition()
        self.steps = [{"key": k, "name": n, "desc": d, "state": "pending", "message": ""}
                      for k, n, d in (UPDATE_STEPS if kind == "update" else CHECK_STEPS)]

    # -- 事件 ------------------------------------------------------
    def emit(self, etype, **data):
        with self._cond:
            ev = dict(data)
            ev["type"] = etype
            ev["seq"] = len(self.events)
            ev["ts"] = time.time()
            self.events.append(ev)
            self._cond.notify_all()
        return ev

    def add_schedule_id(self, schedule_id):
        schedule_id = str(schedule_id or "")
        if not schedule_id:
            return
        with self._cond:
            if schedule_id not in self.schedule_ids:
                self.schedule_ids.append(schedule_id)

    def schedule_ids_snapshot(self):
        """回写调度结果时取快照：与 add_schedule_id 同锁，避免复用竞态漏回写。"""
        with self._cond:
            return list(self.schedule_ids)

    def log(self, message, level="info"):
        self.emit("log", level=level, message=str(message))

    def step(self, key, state, message=""):
        with self._cond:
            for s in self.steps:
                if s["key"] == key:
                    s["state"] = state
                    s["message"] = message
                    break
        self.emit("step", key=key, state=state, message=message)

    def finish(self, ok, message=""):
        with self._cond:
            self.finished = True
            self.ok = ok
            self.final_message = message
            self._cond.notify_all()
        self.emit("done", ok=ok, message=message)

    # -- 订阅 ------------------------------------------------------
    def snapshot(self):
        with self._cond:
            return {"id": self.id, "kind": self.kind, "targets": self.targets,
                    "tag": self.tag, "created": self.created, "finished": self.finished,
                    "ok": self.ok, "auto": self.auto, "schedule_id": self.schedule_id,
                    "check_exclude": list(self.check_exclude),
                    "schedule_ids": list(self.schedule_ids),
                    "message": self.final_message,
                    "steps": [dict(s) for s in self.steps],
                    "event_count": len(self.events)}

    def wait_events(self, idx, timeout=15):
        """返回 (从 idx 开始的新事件, 是否已结束)"""
        with self._cond:
            if idx >= len(self.events) and not self.finished:
                self._cond.wait(timeout)
            return list(self.events[idx:]), self.finished


class _ReconcileJob(object):
    """启动对账时给 restore_container 的日志桩（带 manager 以便写 IPAM 标记）。"""

    def __init__(self, manager, say):
        self.manager = manager
        self._say = say

    def log(self, message, level="info"):
        self._say(str(message))


class JobManager(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.jobs = {}
        self.order = []
        self._lock = threading.Lock()
        self._busy = None                 # 正在执行的更新任务 id（同时只允许一个）
        self._check_busy = None           # 正在执行的检测任务 id（同时只允许一个）
        # 管理写（docker_ops）与 update 任务的共享写锁（中-9）：以计数实现，
        # 与 _busy/_check_busy 同在 self._lock 下判定，保证「查忙 + 占位」原子。
        # 管理写占位期间不许新建 update/check，反之亦然 —— 搬运中间态里手动
        # 删镜像/停容器，正是把容器卡进「已删未建」的经典路径。
        self._mgmt_writes = 0
        self.reconcile_notes = []         # 启动对账结论，概览提示用
        self._finish_hook = None          # 任务结束回调，调度器用它回写结果
        self.data_dir = cfg.get("data_dir") or "/data"
        try:
            os.makedirs(self.data_dir, exist_ok=True)
        except Exception:
            pass
        self.history_path = os.path.join(self.data_dir, "history.json")
        self.history = self._load_history()

    def set_on_finish(self, fn):
        self._finish_hook = fn

    def is_busy(self):
        with self._lock:
            return bool(self._busy)

    def is_any_busy(self):
        with self._lock:
            return bool(self._busy or self._check_busy or self._mgmt_writes)

    # -- 共享写锁（中-9）--------------------------------------------
    def acquire_mgmt_write(self):
        """管理写接口占位。update/check 在跑时拒绝并明说原因，不排队。

        任务内部的写操作不走这里（它们本就持有 _busy 占位），不会死锁。
        调用方必须在 finally 里 release_mgmt_write()。
        """
        with self._lock:
            if self._busy:
                raise BusyError("更新任务正在执行，管理写操作已拒绝 —— "
                                "搬运中间态里删镜像/停容器会把容器卡进"
                                "「已删未建」，请等任务跑完再试")
            if self._check_busy:
                raise BusyError("检测任务正在执行，管理写操作已拒绝，"
                                "请等它跑完再试")
            self._mgmt_writes += 1

    def release_mgmt_write(self):
        with self._lock:
            if self._mgmt_writes > 0:
                self._mgmt_writes -= 1

    # -- 意图落盘（高-3）/ IPAM 标记（中-8）--------------------------
    # 两者都落 /data：intents.json 存更新/搬运的阶段与重建快照（快照含 env，
    # 文件权限 600），ipam.json 存孤儿端点嫌疑标记。进程被杀/重启后靠它们
    # 对账与提示，而不是靠人记得日志里闪过的一行 warn。
    def _intents_path(self):
        return os.path.join(self.data_dir, "intents.json")

    def _ipam_path(self):
        return os.path.join(self.data_dir, "ipam.json")

    @staticmethod
    def _atomic_write_json(path, payload, mode=0o600):
        """0600 + fsync + 不可预测 tmp 名（mkstemp 同目录）原子落盘。

        所有数据文件统一走这里：settings/history/state/last_check/
        intents/ipam 含调度目标、env 快照等，一律 0600。
        """
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory,
                                   prefix=".%s." % os.path.basename(path),
                                   suffix=".tmp")
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
            try:
                os.chmod(path, mode)
            except Exception:                               # noqa: BLE001
                pass
            try:                  # 目录 fsync：rename 本身也要落盘
                dfd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except Exception:                               # noqa: BLE001
                pass
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except Exception:                           # noqa: BLE001
                    pass

    def _load_json_list(self, path, key):
        with _persist_lock:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                return []
            except Exception as e:                          # noqa: BLE001
                _quarantine_corrupt(path, e)
                return []
            items = raw.get(key) if isinstance(raw, dict) else raw
            if items is None:
                return []
            if not isinstance(items, list):
                _quarantine_corrupt(path, "%s 不是列表" % key)
                return []
            return [x for x in items if isinstance(x, dict)]

    def intents(self):
        with _persist_lock:
            return self._load_json_list(self._intents_path(), "intents")

    def _save_intents(self, items):
        try:
            self._atomic_write_json(self._intents_path(), {"intents": items})
        except Exception as e:                              # noqa: BLE001
            _warn("意图记录写入失败（%s）：%s" % (self._intents_path(), e))

    def intent_begin(self, job, container, repo, from_tag, to_tag, snapshot,
                     kind="update"):
        """更新/搬运开始前落盘意图。同一任务同一容器只留一条。"""
        with _persist_lock:
            items = [x for x in self.intents()
                     if not (x.get("job_id") == job.id
                             and x.get("container") == container)]
            items.append({
                "id": "%s:%s" % (job.id, container),
                "job_id": job.id, "container": container, "repo": repo,
                "from_tag": from_tag, "to_tag": to_tag, "kind": kind,
                "stage": "planned", "snapshot": dict(snapshot or {}),
                "created": time.time(), "updated": time.time(), "note": "",
            })
            self._save_intents(items)

    def intent_stage(self, job_id, container, stage, snapshot=None, note=None,
                     kind=None):
        """推进阶段；snapshot 变化时同步更新（搬运切到版本号 tag 后，
        安全重建点就变成版本号 payload，旧 latest 记录可能已被删）。"""
        with _persist_lock:
            items = self.intents()
            for x in items:
                if x.get("job_id") == job_id and x.get("container") == container:
                    x["stage"] = stage
                    x["updated"] = time.time()
                    if snapshot is not None:
                        x["snapshot"] = dict(snapshot)
                    if note is not None:
                        x["note"] = str(note)[:300]
                    if kind:
                        x["kind"] = kind
                    break
            else:
                return False
            self._save_intents(items)
            return True

    def intent_clear(self, job_id=None, container=None, intent_id=None):
        with _persist_lock:
            items = self.intents()
            keep = []
            for x in items:
                hit = ((intent_id and x.get("id") == intent_id)
                       or (job_id and x.get("job_id") == job_id
                           and (container is None
                                or x.get("container") == container)))
                if not hit:
                    keep.append(x)
            if len(keep) != len(items):
                self._save_intents(keep)
            return len(items) - len(keep)

    def _sweep_job_intents(self, job):
        """任务正常结束：清掉本任务的意图，只留 attention（需人工处理）。

        进程被杀时走不到这里，意图原样保留给启动对账 —— 这正是落盘的意义。
        """
        with _persist_lock:
            items = self.intents()
            keep = [x for x in items
                    if not (x.get("job_id") == job.id
                            and not str(x.get("stage") or "").startswith("attention"))]
            if len(keep) != len(items):
                self._save_intents(keep)

    def ipam_marks(self):
        with _persist_lock:
            return self._load_json_list(self._ipam_path(), "marks")

    def ipam_mark(self, container, kind, network="", ip="", context=""):
        """写/刷新一条 IPAM 嫌疑标记（同容器同类同 IP 去重计数）。"""
        with _persist_lock:
            items = self.ipam_marks()
            for x in items:
                if (x.get("container") == container and x.get("kind") == kind
                        and x.get("ip") == ip and x.get("network") == network):
                    x["count"] = int(x.get("count") or 1) + 1
                    x["updated"] = time.time()
                    if context:
                        x["context"] = str(context)[:300]
                    break
            else:
                items.append({
                    "id": uuid.uuid4().hex[:12], "container": container,
                    "kind": kind, "network": network, "ip": ip,
                    "context": str(context or "")[:300], "count": 1,
                    "created": time.time(), "updated": time.time(),
                })
            try:
                self._atomic_write_json(self._ipam_path(), {"marks": items})
            except Exception as e:                          # noqa: BLE001
                _warn("IPAM 标记写入失败：%s" % e)

    def ipam_clear(self, mark_id=None, container=None):
        with _persist_lock:
            items = self.ipam_marks()
            keep = [x for x in items
                    if not ((mark_id and x.get("id") == mark_id)
                            or (container and x.get("container") == container))]
            if len(keep) != len(items):
                try:
                    self._atomic_write_json(self._ipam_path(), {"marks": keep})
                except Exception as e:                      # noqa: BLE001
                    _warn("IPAM 标记写入失败：%s" % e)
            return len(items) - len(keep)

    def alerts(self):
        """概览提示数据：意图不下发 snapshot（里面有 env）。"""
        public_intents = []
        for x in self.intents():
            public_intents.append({
                k: x.get(k) for k in
                ("id", "job_id", "container", "repo", "from_tag", "to_tag",
                 "kind", "stage", "note", "created", "updated")})
        return {"intents": public_intents, "ipam": self.ipam_marks(),
                "reconcile": list(self.reconcile_notes)}

    # -- 启动对账（高-3）--------------------------------------------
    def reconcile(self, ik, log=None, tries=3, gap=5, poll=1):
        """进程启动后对账未完成意图。自动动作只做确定性恢复：

          · 容器消失且有快照 → 按快照重建并验证 running+tag，成功清意图；
          · 已切到目标 tag 且 running / 还没动过（planned/pulling 且仍是
            原 tag）→ 判定已收尾，清意图并记一笔；
          · 停在版本号 tag（搬运半途）/ 状态异常 → 只提示、保留意图，
            不在启动时自动切回 latest（避免与调度/人工操作打架，
            概览与检测都会提示切回，人工点一次即可）。
        返回提示列表（同时存 self.reconcile_notes 供概览展示）。
        """
        say = log or (lambda m: _warn(m))
        notes = []
        items = self.intents()
        if not items:
            self.reconcile_notes = []
            return notes
        try:
            live = {c.get("name"): c for c in A.get_containers(ik)}
        except Exception as e:                              # noqa: BLE001
            notes.append("启动对账没读到容器清单（%s），%d 条未完成意图保留，"
                         "概览会持续提示" % (e, len(items)))
            self.reconcile_notes = notes
            for n in notes:
                say(n)
            return notes
        for x in items:
            name = x.get("container") or "?"
            stage = str(x.get("stage") or "")
            cur = live.get(name)
            if cur is None:
                snap = x.get("snapshot") or {}
                if snap.get("name") and snap.get("image"):
                    stub = _ReconcileJob(self, say)
                    ok = restore_container(ik, stub, snap,
                                           tries=tries, gap=gap, poll=poll)
                    if ok:
                        self.intent_clear(intent_id=x.get("id"))
                        notes.append("对账：%s 在上次任务（阶段 %s）后消失，"
                                     "已按快照重建并验证运行" % (name, stage))
                    else:
                        self.intent_stage(x.get("job_id"), name,
                                          "attention:reconcile-gone",
                                          note="启动对账重建失败，容器仍不存在")
                        notes.append("对账：%s 不存在且快照重建失败（阶段 %s），"
                                     "请到爱快后台手动处理" % (name, stage))
                else:
                    notes.append("对账：%s 不存在且意图里没有可用快照"
                                 "（阶段 %s），请手动处理" % (name, stage))
                continue
            declared = _declared_tag(cur)
            running = cur.get("state") == "running"
            if declared == x.get("to_tag") and (running or stage.startswith("attention")):
                if running:
                    self.intent_clear(intent_id=x.get("id"))
                    notes.append("对账：%s 已在目标 tag %s 且运行中，"
                                 "上次任务实际已完成，意图已清除"
                                 % (name, x.get("to_tag")))
                    continue
            if stage in ("planned", "pulling") and declared == x.get("from_tag"):
                self.intent_clear(intent_id=x.get("id"))
                notes.append("对账：%s 仍在原 tag %s，上次任务在改动容器前"
                             "中断（阶段 %s），无需处理，意图已清除"
                             % (name, x.get("from_tag"), stage))
                continue
            if not running:
                if cur.get("ipaddr"):
                    self.ipam_mark(name, "created_fixed_ip",
                                   network=cur.get("interface") or "",
                                   ip=cur.get("ipaddr") or "",
                                   context="启动对账发现容器状态 %s（%s）"
                                           % (cur.get("state"), cur.get("status")))
                notes.append("对账：%s 状态异常（%s，声明 %s，停在阶段 %s），"
                             "请查容器日志；卡 Created + 固定 IP 多半是 "
                             "IPAM 残留（docs/ipam-endpoint-ghost.md）"
                             % (name, cur.get("status") or cur.get("state"),
                                declared or "未知", stage))
                continue
            # running 但 tag 对不上目标：典型是搬运停在版本号 tag
            notes.append("对账：%s 停在 %s（目标 %s，阶段 %s），内容可能已是"
                         "最新但不再跟随 %s —— 请在概览点「切到 latest」"
                         "或指定版本切回" % (name, declared or "未知",
                                             x.get("to_tag"), stage,
                                             x.get("to_tag")))
        self.reconcile_notes = notes
        for n in notes:
            say(n)
        return notes

    # -- 持久化 ----------------------------------------------------
    def _load_history(self):
        with _persist_lock:
            raw = _load_json(self.history_path, list)
            if raw is None:
                return []
            return [x for x in raw if isinstance(x, dict)]

    @staticmethod
    def _extract_logs(job):
        """抽出任务的日志事件随历史一起落盘，供事后回看现场。

        两点取舍：
        - 只留 log 事件（step/progress 是过程量，steps 里已有最终状态）；
        - 丢掉 **API 往返原文**（`POST /Action/...` 与 `← {...}`）。那是实时终端里
          看的调试细节，响应体是原始 JSON（容器 env 等可能带凭据），不该长期落盘。
          其余 debug 行（如「登录成功」）保留，它们对事后排查有用。
        """
        out = []
        for ev in job.events:
            if ev.get("type") != "log":
                continue
            msg = ev.get("message")
            if not msg:
                continue
            lv = ev.get("level") or "info"
            if lv == "debug" and (msg.startswith("POST ") or msg.startswith("← ")):
                continue
            out.append({"ts": ev.get("ts") or 0, "level": lv, "message": msg})
        return out[-LOG_KEEP:]

    def find_history(self, job_id):
        """按任务 id 取一条历史（含日志明细）"""
        for h in self.history:
            if h.get("id") == job_id:
                return h
        return None

    def _save_history(self, job):
        with _persist_lock:
            self.history.insert(0, {
                "id": job.id, "kind": job.kind, "targets": job.targets, "tag": job.tag,
                "created": job.created, "ok": job.ok,
                "finished_at": time.time(), "steps": job.steps,
                "message": job.final_message or "",
                "logs": self._extract_logs(job),
            })
            del self.history[HISTORY_LIMIT:]
            try:
                self._atomic_write_json(self.history_path, self.history)
            except Exception as e:                            # noqa: BLE001
                _warn("历史记录写入失败（%s）：%s" % (self.history_path, e))

    # -- 生命周期 --------------------------------------------------
    def create(self, kind, targets, tag=None, auto=False, schedule_id="", dry=None,
               check_exclude=None):
        with self._lock:
            # 三方互斥（中-9）：update / check / 管理写同一时刻只许一方。
            # check 与 update 并发会把搬运中间态写进 last_check/state；
            # 管理写与 update 并发能把容器卡进「已删未建」。判定与占位
            # 都在 self._lock 内完成，不存在「查完忙、占位前被插队」。
            if self._mgmt_writes:
                raise BusyError("管理写操作正在执行，本次任务已跳过，稍后再试")
            if kind == "update":
                if self._busy:
                    raise BusyError("已有更新任务在执行，请等它跑完再试")
                if self._check_busy:
                    raise BusyError("检测任务正在执行，更新已跳过，"
                                    "请等检测跑完再试")
            # 检测任务也互斥：多个标签页 / 自动检测与手动点击重叠时会重复打
            # 爱快和加速源。策略是「复用」而不是「拒绝」—— 前端拿到的还是
            # 同一个 job id，照样能订阅，不会报错打断用户。
            # 但 update 在跑时检测必须跳过（中-9）：中间态结论写进
            # last_check 会误导概览很久。
            elif kind == "check":
                if self._busy:
                    raise BusyError("更新任务正在执行，检测已跳过 —— "
                                    "避免把更新中间态写进检测结论")
                cur = self.jobs.get(self._check_busy) if self._check_busy else None
                if cur is not None and not cur.finished:
                    cur.add_schedule_id(schedule_id)
                    return cur

            job = Job(kind, targets, tag, auto=auto, schedule_id=schedule_id, dry=dry,
                      check_exclude=check_exclude)
            job.manager = self
            if kind == "update":
                self._busy = job.id
            else:
                self._check_busy = job.id
            self.jobs[job.id] = job
            self.order.append(job.id)
            while len(self.order) > HISTORY_LIMIT:
                old = self.order.pop(0)
                self.jobs.pop(old, None)
        # 线程创建/启动可能失败（典型：can't start new thread）。若不回滚，
        # 互斥位会永远悬着 —— 更新功能就此永久失效，只能重启容器恢复。
        try:
            t = threading.Thread(target=self._run, args=(job,), daemon=True)
            t.start()
        except Exception:
            with self._lock:
                if kind == "update" and self._busy == job.id:
                    self._busy = None
                elif kind == "check" and self._check_busy == job.id:
                    self._check_busy = None
                self.jobs.pop(job.id, None)
                try:
                    self.order.remove(job.id)
                except ValueError:
                    pass
            raise
        return job

    def get(self, jid):
        return self.jobs.get(jid)

    # -- 实际执行 --------------------------------------------------
    def _run(self, job):
        ctx = A.Ctx(logger=lambda m, level="info": job.log(m, level), verbose=True)
        ok, msg = False, ""
        try:
            if job.kind == "update":
                ok, msg = self._run_update(job, ctx)
            else:
                ok, msg = self._run_check(job, ctx)
        except A.IKuaiError as e:
            msg = str(e)
            job.log("❌ " + msg, level="error")
        except Exception as e:                        # noqa: BLE001
            msg = "%s: %s" % (type(e).__name__, e)
            job.log("❌ 未预期的异常 " + msg, level="error")
        finally:
            if job.kind == "update":
                with self._lock:
                    if self._busy == job.id:
                        self._busy = None
            else:
                with self._lock:
                    if self._check_busy == job.id:
                        self._check_busy = None
            job.finish(ok, msg)
            if job.kind == "update":
                self._sweep_job_intents(job)
            self._save_history(job)
            hook = self._finish_hook
            if hook:
                try:
                    hook(job)                 # 调度器据此回写定时任务的执行结果
                except Exception as e:        # noqa: BLE001
                    job.log("调度结果回写失败：%s" % e, level="warn")

    def _update_container(self, job, ik, payload, snapshot, want_tag):
        """下发 docker_container.update，异常时回读判定，绝不盲目冒泡。

        爱快 update 是先删后建：请求超时/断连/会话过期时，结果完全不确定 ——
        可能没执行、可能已切好、也可能删了旧容器没建回来。旧代码三处 update
        都无 try，异常直接冒泡中断整批，容器消失也无人重建。
        这里异常后回读容器定性：
          · 已声明目标 tag → 实际已切过去，按成功继续；
          · 容器消失 → 立刻用快照重建，记单容器失败；
          · 还在但没切 → 记单容器失败，整批继续；
          · 回读本身失败 → 结果未知，记失败并明说，不假装恢复。
        返回 (ok, 说明)。
        """
        name = payload.get("name")
        try:
            ik.call("docker_container", "update", payload)
            return True, ""
        except Exception as e:                              # noqa: BLE001
            job.log("⚠ %s 的 update 请求异常（%s）—— 结果不确定，回读容器确认"
                    % (name, e), level="warn")
        try:
            live = {c.get("name"): c for c in A.get_containers(ik)}.get(name)
        except Exception as e:                              # noqa: BLE001
            return False, ("update 请求异常且回读容器也失败（%s），"
                           "无法确认 %s 的实际状态，请到爱快后台核对" % (e, name))
        if live:
            declared = _declared_tag(live)
            if declared == want_tag:
                job.log("ℹ 回读确认 %s 已切到 %s（update 实际已生效），按成功继续"
                        % (name, want_tag))
                return True, ""
            if declared is None:
                owner = A.image_owner(ik, name) or {}
                if (str(owner.get("repo") or "") == A.repo_of(live.get("image") or "")
                        and A.tag_matches(owner.get("tag"), want_tag)):
                    job.log("ℹ 回读确认 %s 已切到 %s（占用关系），按成功继续"
                            % (name, want_tag))
                    return True, ""
            return False, ("update 请求异常，容器还在但仍声明 %s，没切到 %s"
                           % (declared or live.get("image") or "未知", want_tag))
        restored = restore_container(ik, job, snapshot)
        return False, ("update 请求异常且容器消失，%s"
                       % ("已按原配置重建，服务不受影响" if restored
                          else "快照重建也失败，容器不存在"))

    # -- 更新流程 --------------------------------------------------
    def _run_update(self, job, ctx):
        cfg = self.cfg
        targets = job.targets
        # 本次任务的有效干跑值：手动请求传来什么就是什么；定时任务没传，
        # 回退到环境变量 DRY_RUN 的默认值。算好后注入 IKuai 实例，
        # 全流程只认这一个值，绝不读/写全局可变状态（见 ikuai_api.IKuai）。
        dry = job.dry if job.dry is not None else bool(cfg.get("dry_run"))

        # 1. 登录
        job.step("login", "running", "正在登录 %s" % cfg["router"]["url"])
        job.log("登录爱快 %s（账号 %s）" % (cfg["router"]["url"], cfg["router"]["username"]))
        ik = A.IKuai(cfg, ctx, dry_run=dry)
        ik.login()
        job.step("login", "done", "会话已建立")

        # 2. 读取容器与配置
        job.step("inspect", "running", "读取容器清单")
        cs = A.get_containers(ik)
        if not cs:
            job.step("inspect", "failed", "没读到容器")
            raise A.IKuaiError("没读到任何容器，请确认爱快 Docker 服务在运行")
        by_name = {c["name"]: c for c in cs}
        # 单容器隔离从计划阶段就开始：目标被改名/删除、inspect 读不到，
        # 只记这个容器失败，其余照常处理（定时任务最怕一个坏目标整晚白跑）。
        failures = []
        missing = [n for n in targets if n not in by_name]
        for n in missing:
            job.log("❌ 找不到容器 %s（可能已改名或删除），跳过它、其余继续" % n,
                    level="error")
            failures.append(n)
        job.log("共 %d 个容器，本次处理 %d 个：%s"
                % (len(cs), len(targets), "、".join(targets)))

        plans = []
        for name in targets:
            if name not in by_name:
                continue
            c = by_name[name]
            try:
                insp = A.get_inspect(ik, c["id"])
            except Exception as e:                          # noqa: BLE001
                job.log("❌ %s 读取 inspect 失败（%s），无法确认现有配置，"
                        "跳过该容器、保持原状" % (name, e), level="error")
                failures.append(name)
                continue
            ns, iname, cur_tag = A.split_image(c["image"])
            new_tag = job.tag or cur_tag
            job.log("  %s  当前 %s:%s  → 目标 %s:%s"
                    % (name, A.repo_of(c["image"]), cur_tag, A.repo_of(c["image"]), new_tag))
            job.log("    挂载 %s | IP %s | 自启 %s"
                    % (c.get("mounts") or "无", c.get("ipaddr") or "无", c.get("auto_start")))
            plans.append((c, insp, ns, iname, cur_tag, new_tag))
        if not plans:
            job.step("inspect", "failed", "没有可处理的容器")
            return False, ("处理 %d 个容器，其中 %d 个未成功：%s"
                           % (len(targets), len(failures), "、".join(failures)))
        job.step("inspect", "done", "已回读 %d 个容器的配置" % len(plans))

        # 上游检测统一用「爱快自己配置的加速源」——检测的源必须和拉取的源一致，
        # 否则会出现「页面说有新版、爱快点下去却拉不到」的错位。
        # 手动点击时只有在「爱快拒绝重新拉取」时才需要查上游，所以做成用到才查。
        _regs = {"v": None}

        def registries():
            if _regs["v"] is None:
                try:
                    _regs["v"] = A.resolve_registries(ik, cfg, job.log)
                except Exception as e:                      # noqa: BLE001
                    _regs["v"] = []
                    job.log("读取加速源失败（%s），本轮不查上游" % e, level="warn")
            return _regs["v"]

        def local_sig(tag):
            """本地 repo:tag 记录的镜像 ID —— 和上游 config.digest 同层可比。

            用**精确**查（`exact_image`），不走「同仓库唯一就认领」的回退：
            否则目标 tag 还没拉过时，会把仓库里另一条记录的内容当成它的内容。
            """
            return str((A.exact_image(ik, repo, tag) or {}).get("id") or "")

        _upstream_cache = {}

        def upstream_of(tag):
            """查上游，返回 (manifest digest, amd64 config digest, 命中的源)。

            同一任务内按 repo:tag 缓存：预检、already 核对、落地核对会
            多次问同一个 tag，没必要重复打 registry（坏源超时一次就是几十秒）。
            """
            key = (repo, tag)
            if key not in _upstream_cache:
                try:
                    _upstream_cache[key] = A.remote_platform_digest(
                        registries(), repo, tag, ctx, cfg["timeout"])
                except Exception as e:                      # noqa: BLE001
                    job.log("上游内容查询失败（%s）" % e, level="warn")
                    _upstream_cache[key] = ("", "", "")
            return _upstream_cache[key]

        def stale_of(tag):
            """本地内容 vs 上游内容，返回 True=落后 / False=一致 / None=判不了。"""
            _man, _cfg, _src = upstream_of(tag)
            _ls = local_sig(tag)
            if not (A.norm_digest(_ls) and A.norm_digest(_cfg)):
                return None, _man, _cfg, _src
            if not A.same_content(_ls, _cfg):
                job.log("本地镜像 %s ≠ 上游内容 %s（命中 %s）—— 本地这份是旧的"
                        % (A.norm_digest(_ls)[:12], A.norm_digest(_cfg)[:12],
                           _src or "上游"), level="warn")
            return A.same_content(_ls, _cfg) is False, _man, _cfg, _src

        # 一个容器失败不再中断整批：定时任务里最怕「一个卡住整晚白跑」，
        # 所以单个容器出错只记账，继续处理后面的（failures 已含计划阶段的）。
        total = len(plans)
        for idx, (c, insp, ns, iname, cur_tag, new_tag) in enumerate(plans, 1):
            # 单容器隔离兜底：上面各分支已尽量把失败收敛成 failures 记账，
            # 但任何未预期异常（爱快返回怪数据、字段类型变化等）也不能中断整批。
            try:
                head = "[%d/%d] %s" % (idx, total, c["name"])
                job.emit("progress", current=idx, total=total, container=c["name"])
                job.log("", level="plain")
                job.log("═══ %s  %s:%s → %s ═══" % (head, A.repo_of(c["image"]), cur_tag, new_tag))
                repo = A.repo_of(c["image"])
                digest_key = "%s:%s" % (repo, new_tag)
                upstream, upstream_src = "", ""
                pull_t = int(cfg.get("pull_timeout") or 900)
                # 容器在不在用目标 tag —— 只看容器**自己声明的 tag**（理由见下方长注释）。
                # 提前到这里，是因为上面「定时先看上游变没变」也要用它。
                using_it = (cur_tag == new_tag)

                # ---- 拉之前先确认上游到底有没有这个 tag ----
                # 爱快对「本地没有、上游也没有」的 tag 不会报错，它会照常下发一个下载
                # 任务、一个字节都不下，然后让「等待下载」白等满整个超时（默认 600s），
                # 最后吐一句「超时」—— 原因还是错的。tag 拼错、上游删了某个版本都属于
                # 「等再久也不会有结果」，所以这里先问清楚再决定要不要拉。
                tag_state, tag_detail = A.remote_tag_exists(
                    registries(), repo, new_tag, ctx, cfg["timeout"])
                if tag_state == "no":
                    job.step("pull", "failed", "上游没有这个 tag")
                    job.log("❌ %s：上游（%s）没有 %s:%s 这个 tag。"
                            "拼错了、或者上游把这个版本删了，都属于「等再久也不会有结果」，"
                            "所以没有发起下载（省掉一整轮下载超时）。"
                            "请用行内「指定版本」从列表里选一个真实存在的版本。"
                            % (c["name"], tag_detail, repo, new_tag), level="error")
                    failures.append(c["name"])
                    continue
                if tag_state == "unknown":
                    job.log("⚠ 无法确认上游是否有 %s:%s（%s）—— 继续按正常流程拉取，"
                            "下载仍受 %ds 超时限制"
                            % (repo, new_tag, tag_detail, pull_t), level="warn")
                else:
                    job.log("上游确认存在 %s:%s（命中 %s）" % (repo, new_tag, tag_detail))

                # 定时任务（auto）先看本地镜像和上游**内容**是不是同一份。只有真的不同
                # 才值得走一遍拉取 + 重启；否则每次定时跑都重启容器会平白中断服务。
                #
                # 判据从「上游 digest vs 自己上次记的 digest」改成「本地镜像 ID vs 上游
                # amd64 的 config.digest」—— 前者是拿自己记的数字跟自己比：上游一变就
                # 把新 digest 记成基准，报告被自我消化，于是永远报「已是最新」（线上
                # 踩过：mihomo 报过一次之后永久安静）。后者才回答得了「本地这份落后没有」。
                if job.auto:
                    job.step("pull", "running", "比对上游内容")
                    _stale, upstream, _up_cfg, upstream_src = stale_of(new_tag)
                    if _stale is None and upstream:
                        # 源没给清单正文 → 退回「上游清单 digest 有没有变」
                        _known = self._seen_digest(digest_key)
                        if _known is None:
                            job.log("没有 %s 的历史记录，按实际拉取结果决定是否重启"
                                    % digest_key)
                        elif _known == upstream:
                            _stale = False
                    if _stale is False and using_it:
                        # 已确认与上游一致：last_check 的旧结论失效
                        # （干跑不落盘、不失效任何东西）
                        if not dry:
                            self._invalidate_last_check(digest_key)
                        job.step("pull", "skipped", "内容未变化")
                        job.step("download", "skipped", "无需下载")
                        job.step("update", "skipped", "内容无变化，跳过重启")
                        job.step("verify", "skipped", "容器保持原状")
                        cur = {x["name"]: x for x in A.get_containers(ik)}.get(c["name"]) or {}
                        job.log("✅ %s 本地镜像与上游是同一份内容（%s），跳过更新，容器不重启"
                                "（当前：%s）" % (c["name"], upstream_src or "上游",
                                                 cur.get("status") or "运行中"))
                        continue
                    if _stale is False and not using_it:
                        job.log("内容没有变化，但容器还挂在 %s 上 → 仍然要重启才能切到 %s"
                                % (cur_tag, new_tag), level="warn")

                # 意图落盘（高-3）：从这里开始可能发生写操作（删记录/搬运/
                # 拉取/切换）。先把阶段与重建快照原子落盘，进程被杀/重启后
                # 启动对账能知道停在哪一步、容器该是什么样。干跑不落盘。
                if not dry:
                    _snap0, _ = A.container_payload(c, insp)
                    self.intent_begin(job, c["name"], repo, cur_tag, new_tag,
                                      _snap0)

                # ---- 预检：本地已有同名同 tag 的记录，而内容确实落后于上游 ----
                # 爱快判断「要不要下载」只看**同名同 tag 的本地记录在不在**，不比对内容。
                # 而它表达「我不下」的方式有两种，第二种极其坑人：
                #   ① 回 `已存在相同内容 该镜像已存在，请勿重复下载` → 走下面 already 分支；
                #   ② **回成功**、也下发一条任务，实际一个字节都不下 → 落到下面
                #      wait_for_image 白白等满整个下载超时（默认 900 秒），最后只吐一句
                #      「镜像已存在但拉取时间未更新（可能本来就是最新）」。
                #      可检测刚刚明明说「有新版本」—— 这句话纯属误导。
                #      2026-10-22 11:37 ddnsto 线上就是这么「失败」的。
                #
                # 所以在 install 之前就核一次内容：确实落后就别指望爱快，直接分情况处理，
                # 不空等一整个下载超时。
                if not dry:
                    _pre = A.exact_image(ik, repo, new_tag)
                    if _pre:
                        _pstale, upstream, _pcfg, upstream_src = stale_of(new_tag)
                        if _pstale is True:
                            if new_tag == "latest":
                                job.log("⚠ 本地 %s:%s 的内容落后于上游，而爱快对同名 tag 一律"
                                        "不肯重新下载（有时连错都不报，只是空跑）"
                                        "→ 直接走搬运，不空等下载超时"
                                        % (iname, new_tag), level="warn")
                                job.step("pull", "done", "改走搬运（本地记录内容落后）")
                                _ok, _msg = self._hoist_latest(job, ik, ctx, c, insp, repo, ns,
                                                               iname, new_tag, _pcfg,
                                                               upstream_src, pull_t)
                                if _ok:
                                    self._remember_if_known(digest_key, upstream, upstream_src)
                                else:
                                    failures.append(c["name"])
                                continue
                            # 版本号 tag 同样无法「原地刷新」：同名同 tag 的记录在，爱快就不下。
                            # 先试着删掉这条旧记录再重拉 —— del_local_image 带安全阀，
                            # 记录上还挂着容器会直接拒删，不会出现「删记录顺带删容器」。
                            _okd, _detail = A.del_local_image(ik, repo, new_tag)
                            if not _okd:
                                job.step("download", "failed", "爱快拒绝重下同名同 tag 镜像")
                                job.step("update", "skipped", "未改动容器")
                                job.step("verify", "skipped", "容器保持原状")
                                job.log("❌ 本地 %s:%s 的内容是旧的，而爱快认为同名 tag 的记录"
                                        "已存在、不会重新下载；想删掉这条记录也不行（%s）。\n"
                                        "   请到爱快后台「Docker → 本地镜像」手动删掉它后重试；"
                                        "或改用「指定版本」换一个 tag。"
                                        % (iname, new_tag, _detail), level="error")
                                failures.append(c["name"])
                                continue
                            job.log("本地 %s:%s 的内容与上游不同、同 tag 又无法原地刷新 → "
                                    "已删掉这条旧记录，改为重新下载（%s）"
                                    % (iname, new_tag, _detail), level="warn")

                # 3. 拉镜像
                job.step("pull", "running", "拉取 %s:%s" % (iname, new_tag))
                payload, unmapped = A.container_payload(c, insp, tag=new_tag)
                # 兜底快照：万一爱快把容器删了没建回来，用它按原样重建
                p_orig, _ = A.container_payload(c, insp)
                # 不把 env/cmd 写入普通日志；它们可能包含 API 密钥、密码和内部路径。
                job.log("容器参数摘要：镜像=%s，挂载=%s，环境变量=%s，启动命令=%s" % (
                    payload.get("image") or "未设置",
                    "已保留" if payload.get("mounts") else "无",
                    "已保留" if payload.get("env") else "无",
                    "已保留" if payload.get("cmd") else "无"))
                if unmapped:
                    job.log("容器声明了 %d 个端口但未做宿主映射（doc_docker 路由直连，属正常）"
                            % unmapped, level="warn")
                # 干跑必须在 install **下发之前**就分支：install 本身就是写操作，
                # 演练若先发它再模拟后续步骤，镜像会被真实拉取，日志却声称
                # 「未做任何修改」。实例级 dry_run 是第二道闸（见 ikuai_api），
                # 这里提前分支保证演练流程连写请求都不构造。
                if dry:
                    job.step("pull", "done", "演练：未下发下载")
                    job.step("download", "done", "演练：跳过等待")
                    job.step("update", "done", "演练：未实际执行")
                    try:
                        cur = {x["name"]: x for x in A.get_containers(ik)}.get(c["name"]) or {}
                        job.step("verify", "done", "演练，保持原状：" + (cur.get("status") or "未知"))
                    except A.IKuaiError:
                        job.step("verify", "done", "演练：未验证")
                    job.log("🔎 演练完成，未对路由器做任何修改（未下发镜像下载）。"
                            "关掉顶栏的「演练」后重跑就会真实执行。",
                            level="warn")
                    continue

                self.intent_stage(job.id, c["name"], "pulling")
                since = int(time.time())
                already = False
                # 拉取前先记下本地镜像的内容指纹（镜像 ID）
                sig_before = A.image_signature(ik, repo, new_tag)
                try:
                    ik.call("docker_image", "install",
                            {"name": iname, "tag": new_tag,
                             "image_logo": c.get("image_logo", ""), "namespace": ns})
                except A.IKuaiError as e:
                    # 爱快在镜像已是最新时会返回「已存在相同内容」类错误，这不是失败
                    if A.is_already_exists(e):
                        already = True
                        job.log("爱快表示 %s:%s 已在本地、拒绝重新下载（它只按记录在不在判断，"
                                "不比对内容）" % (iname, new_tag), level="warn")
                    else:
                        job.step("pull", "failed", "拉取请求失败")
                        job.step("download", "skipped", "未改动容器")
                        job.step("update", "skipped", "未改动容器")
                        job.step("verify", "skipped", "容器保持原状")
                        job.log("❌ %s 拉取 %s:%s 请求失败：%s。跳过该容器、其余继续"
                                % (c["name"], iname, new_tag, e), level="error")
                        failures.append(c["name"])
                        continue
                job.step("pull", "done",
                         "镜像已是最新" if already else "下载任务已下发")

                # 「本地已有该镜像」不等于「容器正在用它」。
                # 指定 tag 更新时，镜像可能早就下好了、容器却还挂在旧 tag 上
                # （实测 lucky：2.27.2 早已就绪，容器仍在跑 2.20.2）——
                # 这种情况必须继续往下走重启，否则就是「镜像下好了却没更新容器」。
                #
                # ⚠️ 判断「容器在不在用目标镜像」只看容器**自己声明的 tag**。
                # 曾经用 `tag_matches(image_owner(..)["tag"], new_tag)`，但那是镜像条目的
                # **标签集合**，一条记录可以同时挂多个标签（实测 vaultwarden 的条目就是
                # `"1.37.3,latest"`）。容器明明跑 1.37.3，用集合去匹配 latest 得到 True，
                # 于是被判成「已在用 latest」→ 静默跳过更新，用户点了「切到 latest」
                # 什么也没发生，任务结果还报成功。这是 v1.4.2 的真实事故。
                # `cur_tag` 来自容器声明的镜像名，没写 tag 时 `split_image` 返回 latest，
                # 与爱快前端的口径一致。（`using_it` 已在上面算好。）

                # 镜像与上游一致**且容器已在用它** → 才谈得上是「已是最新」，不必重启。
                #
                # ⚠️ 但「爱快回『已存在相同内容』」**不能**当成「内容一致」：它只检查
                # 同名同 tag 的本地记录在不在，压根不比对内容。旧代码就这么把「拒绝
                # 重新拉取」误判成「已是最新」，于是 latest 容器一旦落后就永远刷不新，
                # 任务还报成功（mihomo / vaultwarden 线上事故）。这里必须再核一次内容。
                if already and using_it:
                    _stale, upstream, _up_cfg, upstream_src = stale_of(new_tag)
                    if _stale is False:
                        job.step("download", "skipped", "无需下载")
                        job.step("update", "skipped", "内容一致，跳过重启")
                        job.step("verify", "skipped", "容器保持原状")
                        self._remember_if_known(digest_key, upstream, upstream_src)
                        cur = {x["name"]: x for x in A.get_containers(ik)}.get(c["name"]) or {}
                        job.log("✅ %s 已是最新（本地镜像 == 上游内容指纹），未做任何改动"
                                "（当前：%s）" % (c["name"], cur.get("status") or "运行中"))
                        continue
                    if _stale is None:
                        # 拿不到上游内容指纹，就只剩爱快那句话可依。别把它说成
                        # 「已是最新」—— 说清楚依据是什么，用户才知道能不能信。
                        job.step("download", "skipped", "无需下载")
                        job.step("update", "skipped", "无法核对内容，按爱快判断跳过")
                        job.step("verify", "skipped", "容器保持原状")
                        job.log("⚠ %s 爱快表示 %s:%s 已在本地、拒绝重新拉取，但没取到上游内容"
                                "指纹，无法确认内容是否真的最新。想强制刷新可用「指定版本」"
                                "填一个新的 tag。" % (c["name"], iname, new_tag), level="warn")
                        continue
                    # _stale is True：本地那份确实是旧的，而爱快拒绝重拉 → 只能「搬运」。
                    if new_tag == "latest":
                        _ok, _msg = self._hoist_latest(job, ik, ctx, c, insp, repo, ns, iname,
                                                       new_tag, _up_cfg, upstream_src, pull_t)
                        if _ok:
                            self._remember_if_known(digest_key, upstream, upstream_src)
                        else:
                            failures.append(c["name"])
                        continue
                    job.step("download", "failed", "爱快拒绝重新拉取")
                    job.step("update", "failed", "内容落后且无法重新拉取")
                    job.step("verify", "skipped", "容器保持原状")
                    job.log("❌ %s 本地 %s:%s 的内容是旧的，但爱快认为同 tag 的记录已存在、"
                            "拒绝重新拉取 —— 同名同 tag 的镜像内容无法原地刷新。\n"
                            "   请到爱快后台「Docker → 本地镜像」删掉 %s 这条记录后重试；"
                            "或改用「指定版本」换一个 tag。"
                            % (c["name"], iname, new_tag, iname), level="error")
                    failures.append(c["name"])
                    continue

                # 「切换 tag」但切换原地打转：容器的镜像记录上**同时挂着当前 tag 和目标 tag**
                # （实测 vaultwarden 的条目就是 `"1.37.3,latest"` —— 容器声明跑 1.37.3，
                # 这条记录另外还挂着 latest）。这时把容器改成 repo:latest，落到的是
                # **同一条记录、同一份内容**；爱快又只按「同名同 tag 的记录是否已存在」
                # 拒拉、**不比对内容**，于是新内容永远进不来。
                #
                # 这里要分两种情况，不能一刀切报失败（v1.4.2 的教训是「什么都报失败」，
                # 反过来「什么都报成功」同样是假话）：
                #   · 记录里的内容**已经等于上游** → 只是换个标签，重启切过去就是对的；
                #   · 内容确实是旧的 → 走「搬运」（拉同内容的版本号 tag 再拐回来）。
                #
                # 注意与「镜像早已下好、只是容器没挂上去」区分开：那种情况目标 tag 是
                # **另一条独立记录**（owner 的 tag 串里没有 new_tag），重启是真能切过去的，
                # 必须继续走原路径，不能误报失败。
                if already and not using_it:
                    own_tag = (A.image_owner(ik, c["name"]) or {}).get("tag") or ""
                    if A.tag_matches(own_tag, cur_tag) and A.tag_matches(own_tag, new_tag):
                        _stale2, upstream, _up_cfg2, upstream_src = stale_of(new_tag)
                        if _stale2 is False:
                            job.log("ℹ %s 这条镜像记录（%s）本来就含 %s，而且内容已是最新 ——"
                                    " 只需把容器切过去，不必重新下载"
                                    % (iname, own_tag, new_tag))
                        elif _stale2 is True and new_tag == "latest":
                            _ok, _msg = self._hoist_latest(job, ik, ctx, c, insp, repo, ns,
                                                           iname, new_tag, _up_cfg2,
                                                           upstream_src, pull_t)
                            if _ok:
                                self._remember_if_known(digest_key, upstream, upstream_src)
                            else:
                                failures.append(c["name"])
                            continue
                        else:
                            job.step("download", "skipped", "爱快拒绝重新拉取")
                            job.step("update", "failed", "未能切到 %s" % new_tag)
                            job.step("verify", "skipped", "容器保持原状")
                            job.log(
                                "❌ %s 没能切到 %s：它在爱快上的镜像记录（%s）已经同时挂着 "
                                "%s 和 %s 两个标签，且是**同一份内容** —— 改成 %s:%s 只是换个"
                                "标签，容器不会真的变新。而爱快认为「%s」本地已存在、拒绝重新"
                                "拉取（已存在相同内容），新内容也就永远进不来。\n"
                                "   请到爱快后台「Docker → 本地镜像」里删掉 %s 这条记录后重试；"
                                "或者改成更新到具体版本号 tag。"
                                % (c["name"], new_tag, own_tag, cur_tag, new_tag, iname,
                                   new_tag, iname, iname),
                                level="error")
                            failures.append(c["name"])
                            continue

                if already:
                    job.log("镜像 %s:%s 已在本地，但容器当前挂在 %s 上 → 跳过下载，直接重启切过去"
                            % (iname, new_tag, cur_tag),
                            level="warn")

                # 4. 等下载（镜像本来就在本地时无需等待）
                if already:
                    job.step("download", "done", "镜像已在本地，跳过等待")
                else:
                    job.step("download", "running", "等待镜像落地")
                    job.log("等待镜像下载完成（最长 %ds）…" % pull_t)
                    done, note = A.wait_for_image(ik, A.repo_of(c["image"]), new_tag, since,
                                                  pull_t, ctx)
                    if done:
                        size = (note.get("size") or 0) / 1048576.0 if isinstance(note, dict) else 0
                        job.step("download", "done", "镜像已就绪 %.1f MB" % size)
                        job.log("镜像下载完成（%.1f MB）" % size)
                    else:
                        # 超时了，但「超时」有两种完全不同的成因，不能混为一谈：
                        #   · 真的在下载，只是慢；
                        #   · **爱快根本没下载**（同名 tag 的记录在，它回成功但一个字节都不下）。
                        # 再核一次内容：本地已经等于上游 → 本就无需下载，继续核对容器即可
                        # （这是「假失败」）；确实落后 → 明说爱快没下，别让用户去调超时白折腾
                        # （引擎卡死时超时调多大都没用）。
                        _astale, _aup, _acfg, _asrc = stale_of(new_tag)
                        if _astale is False:
                            job.step("download", "done", "本地内容已与上游一致，无需下载")
                            job.log("⚠ 爱快没在 %ds 内刷新拉取时间，但本地内容已与上游一致"
                                    "（%s），无需下载 —— 继续核对容器"
                                    % (pull_t, A.norm_digest(_acfg)[:12]), level="warn")
                            upstream = upstream or _aup
                            upstream_src = upstream_src or _asrc
                        else:
                            job.step("download", "failed", note or "超时")
                            if _astale is True:
                                job.log("❌ %s 的 %s 没在 %ds 内下载完成，而且本地内容确实落后"
                                        "于上游（%s ≠ %s）—— 爱快**根本没有真的下载**，"
                                        "不是「本来就是最新」。\n"
                                        "   常见原因：下载任务卡在 task_queue（status=3 "
                                        "progress=10 长期不动）、加速源不通，或 Docker 服务异常。"
                                        "请到爱快后台看「下载任务」的报错；必要时把 Docker "
                                        "服务停一下再启动（docker_server down → up）后重试。"
                                        % (c["name"], new_tag, pull_t,
                                           A.norm_digest(local_sig(new_tag))[:12] or "无",
                                           A.norm_digest(_acfg)[:12] or "未知"), level="error")
                            else:
                                job.log("❌ %s 的镜像未在 %ds 内下载完成（%s）。本次跳过该容器，"
                                        "不会用旧镜像重建。%s"
                                        "若镜像较大或加速源较慢，"
                                        "可在页面的「设置」里把下载超时调大后重试。"
                                        % (c["name"], pull_t, note or "超时",
                                           ("上游已确认存在 %s:%s（命中 %s），所以这是"
                                            "「爱快没下完」，不是 tag 写错了。"
                                            % (repo, new_tag, tag_detail))
                                           if tag_state == "yes" else ""),
                                        level="error")
                            failures.append(c["name"])
                            continue

                # 落地内容核对：下载「完成」（install 时间刷新）不等于内容正确 ——
                # 加速源缓存滞后时，拉到的可能是旧内容。已知上游 config digest 时，
                # 本地内容必须与上游一致才继续；不一致就停下如实失败，绝不把容器
                # 切到旧内容还报成功、更不写 digest 基准。判不了（上游指纹拿不到）
                # 时才退回旧口径继续。
                _lstale, _lup, _lcfg, _lsrc = stale_of(new_tag)
                if _lup:
                    upstream = upstream or _lup
                    upstream_src = upstream_src or _lsrc
                if _lstale is True:
                    job.step("download", "failed", "落地内容与上游不一致")
                    job.step("update", "skipped", "未改动容器")
                    job.step("verify", "skipped", "容器保持原状")
                    job.log("❌ %s:%s 落地后的内容（%s）与上游（%s，命中 %s）不一致，"
                            "多半是加速源缓存滞后。本次不切换容器、不写基准，"
                            "稍后重试或换加速源后再更新。"
                            % (iname, new_tag,
                               A.norm_digest(local_sig(new_tag))[:12] or "无",
                               A.norm_digest(_lcfg)[:12], _lsrc or "上游"),
                            level="error")
                    failures.append(c["name"])
                    continue

                # 爱快对「已是最新」的镜像有时报错、有时只是重新登记并刷新 install 时间，
                # 所以不能只看错误或时间戳。比对镜像 ID（内容指纹）才可靠。
                # 但要带上 using_it：**只有容器本来就在用这个 tag 时**，
                # 「ID 没变」才等价于「无需重启」；容器挂在别的 tag 上时，
                # 哪怕目标镜像 ID 一个字都没变，也必须重启才能切过去。
                sig_after = A.image_signature(ik, repo, new_tag)
                if sig_before and sig_after and sig_after == sig_before and using_it:
                    job.step("update", "skipped", "镜像内容未变化，跳过重启")
                    job.step("verify", "skipped", "容器保持原状")
                    if _lstale is False:
                        self._remember_if_known(digest_key, upstream, upstream_src)
                    cur = {x["name"]: x for x in A.get_containers(ik)}.get(c["name"]) or {}
                    job.log("✅ %s 已是最新版本（镜像 ID 未变），未做任何改动（当前：%s）"
                            % (c["name"], cur.get("status") or "运行中"))
                    continue

                # 5. 就地更新。update 前重读容器+inspect 重拼 payload：
                # 计划快照是任务开始时读的，拉取最长等十几分钟，期间容器可能被
                # 改配置/重建（id 变）/删除。拿陈旧 id 下发会静默空操作，拿陈旧
                # 配置下发会把人工变更覆盖回去。快照 p_orig 同步刷新。
                job.step("update", "running", "就地更新容器")
                try:
                    _c_fresh = {x["name"]: x for x in A.get_containers(ik)}.get(c["name"])
                    if not _c_fresh:
                        raise A.IKuaiError("容器在等待下载期间消失了")
                    _insp_fresh = A.get_inspect(ik, _c_fresh["id"])
                    payload, _unmapped2 = A.container_payload(_c_fresh, _insp_fresh,
                                                              tag=new_tag)
                    p_orig, _ = A.container_payload(_c_fresh, _insp_fresh)
                    c = _c_fresh
                except Exception as e:                          # noqa: BLE001
                    job.step("update", "failed", "重读容器失败")
                    job.step("verify", "skipped", "未改动容器")
                    job.log("❌ %s 更新前重读容器失败（%s），为避免用陈旧配置重建，"
                            "本次跳过该容器" % (c["name"], e), level="error")
                    failures.append(c["name"])
                    continue
                job.log("就地更新容器（docker_container.update，不删容器、配置保留）")
                self.intent_stage(job.id, c["name"], "switching", snapshot=p_orig)
                _upd_ok, _upd_why = self._update_container(job, ik, payload, p_orig,
                                                           new_tag)
                if not _upd_ok:
                    job.step("update", "failed", "update 异常")
                    job.step("verify", "failed", _upd_why)
                    job.log("❌ %s %s" % (c["name"], _upd_why), level="error")
                    failures.append(c["name"])
                    continue
                job.step("update", "done", "更新指令已下发")

                # 6. 验证
                self.intent_stage(job.id, c["name"], "verifying")
                job.step("verify", "running", "等待容器启动")
                after = None
                # 轮询几次而不是死等固定秒数：容器小的话几百毫秒就起来了，
                # 大的（如 vaultwarden、clash）可能要十几秒。
                for _ in range(8):
                    time.sleep(2)
                    after = {x["name"]: x for x in A.get_containers(ik)}.get(c["name"])
                    if after and after.get("state") == "running":
                        break
                if not after:
                    # 爱快 update 是「先删后建」，建失败会连容器一起没掉（线上真踩过）。
                    restored = restore_container(ik, job, p_orig)
                    job.step("verify", "failed",
                             "容器一度消失，已按原配置重建" if restored else "容器丢失且重建失败")
                    if restored:
                        job.log("⚠ %s 这次切换没成功，但容器已按原配置（%s）重建，服务不受影响；"
                                "可以稍后再点一次更新"
                                % (c["name"], p_orig.get("image")), level="warn")
                    else:
                        self.intent_stage(job.id, c["name"],
                                          "attention:container-gone",
                                          note="更新后容器消失且快照重建失败")
                    failures.append(c["name"])
                    continue
                if after.get("state") != "running":
                    self.intent_stage(job.id, c["name"],
                                      "attention:bad-state",
                                      note="更新后状态异常：%s" % after.get("status"))
                    if after.get("ipaddr"):
                        self.ipam_mark(c["name"], "created_fixed_ip",
                                       network=after.get("interface") or "",
                                       ip=after.get("ipaddr") or "",
                                       context="更新后状态 %s（%s）"
                                               % (after.get("state"),
                                                  after.get("status")))
                    job.step("verify", "failed", "状态 %s" % after.get("status"))
                    job.log("❌ %s 更新后状态异常：%s（请到爱快后台查看容器日志）"
                            % (c["name"], after.get("status")), level="error")
                    failures.append(c["name"])
                    continue
                # 关键核对：容器是不是**真的**切到了新镜像。
                # 爱快 update 是异步的，而且容器自身的 image 字段常常不带 tag
                # （实测 lucky 就是 gdy666/lucky），光看「容器 Up」会把
                # 「重建了但仍跑旧镜像」误判成成功 —— 这个坑已经踩过一次。
                # 镜像条目的 containers 字段记录占用关系，是唯一可靠依据；
                # 它有轻微滞后，所以多轮几次。
                owner, ok_owner = None, False
                for _ in range(4):
                    owner = A.image_owner(ik, c["name"])
                    ok_owner = bool(owner and A.tag_matches(owner.get("tag"), new_tag))
                    if ok_owner:
                        break
                    time.sleep(2)
                ok_image = A.tag_matches(A.split_image(after.get("image") or "")[2], new_tag)
                if not ok_owner and not ok_image:
                    shown = "%s:%s" % (owner.get("repo"), owner.get("tag")) if owner else "未知镜像"
                    job.step("verify", "failed", "仍挂在 %s" % (owner.get("tag") if owner else "?"))
                    job.log("❌ %s 重建后仍挂在 %s 上，没切到 %s —— 容器可能被用旧镜像重建了，"
                            "请到爱快后台核对容器的镜像 tag"
                            % (c["name"], shown, new_tag), level="error")
                    failures.append(c["name"])
                    continue
                if not ok_owner:
                    job.log("⚠ 镜像占用关系还没刷新（容器已指向 %s），不影响使用" % new_tag,
                            level="warn")
                # 启动日志核查：容器 Up ≠ 进程在干活。
                # 实测踩过的坑：lucky 2.20→2.27 镜像的 entrypoint 从 /app/lucky
                # 换成了 /app/start.sh，而容器里保存的旧 cmd 被原样回填后污染了
                # 启动脚本（它用 ps|grep 判断"lucky 是否在跑"，匹配到了自己），
                # 结果容器一直 Up、内存只有几十 KB、进程从未启动、端口不监听，
                # 工具却因为只看了 state=running 而报成功。补上这道核查。
                logs = A.get_container_logs(ik, after["id"], limit=12)
                if logs:
                    job.log("容器启动日志（末 %d 行）：" % len(logs))
                    for line in logs[-6:]:
                        job.log("  │ " + line)
                else:
                    job.log("⚠ %s 已重建且处于 running，但容器没有任何日志输出，"
                            "无法确认服务真的在跑 —— 请到爱快后台核对容器日志，"
                            "重点看镜像的启动参数（cmd/入口）是否还适用于新版本"
                            % c["name"], level="warn")
                job.step("verify", "done", "%s · %s" % (after.get("status") or "running", new_tag))
                self._remember_if_known(digest_key, upstream, upstream_src)
                job.log("✅ %s → %s:%s   状态：%s"
                        % (c["name"], (owner or {}).get("repo") or c["repo"], new_tag,
                           after.get("status")))
            except Exception as e:                          # noqa: BLE001
                job.log("❌ %s 处理时出现未预期异常（%s: %s），跳过该容器、其余继续"
                        % (c["name"], type(e).__name__, e), level="error")
                if c["name"] not in failures:
                    failures.append(c["name"])

        if failures:
            return False, ("处理 %d 个容器，其中 %d 个未成功：%s"
                           % (len(targets), len(failures), "、".join(failures)))
        return True, "完成 %d 个容器的更新" % len(targets)

    # -- 搬运：把 latest 落后的内容弄进本地 ---------------------------------
    @staticmethod
    def _live(ik, name, fallback=None):
        """重新读一遍容器 —— **update 会重建容器、id 会变**。

        拿流程开始时那份快照的 id 再 update，爱快会回 ``code:0 Success`` 却
        什么都不做（静默空操作，和 ``docker_image.del`` 一个脾气）。
        2026-10-22 实测：搬运第 3 步切到版本号 tag 后 id 就变了，第 6 步
        「切回 latest」沿用旧 id → 白跑一趟，容器仍声明旧 tag。
        """
        return ({x["name"]: x for x in A.get_containers(ik)}.get(name)
                or fallback or {})

    def _wait_running(self, ik, name, want_tag, tries=8, gap=2):
        """等容器起来并确认它**自己声明的 image** 已经切到 ``want_tag``。

        三层判断，缺一不可：

        1. 只看 `state=running` 不够 —— 爱快 update 是异步的；
        2. **绝不能拿镜像记录的标签集合代替容器声明**。一条记录可以同时挂
           `tag="latest,v1.19.33"`，容器明明还声明着 `v1.19.33`，记录里却有
           latest —— 旧写法据此判成功，「切回 latest」白跑还报 ✅（实测踩到）；
        3. 容器 image 真的不带 tag 时（早期 lucky 那种老数据）才退回看记录，
           并且**要求记录的 repo 与容器 image 的 repo 一致**，不给错配留缝。
        """
        after = None
        for _ in range(tries):
            time.sleep(gap)
            after = {x["name"]: x for x in A.get_containers(ik)}.get(name)
            if after and after.get("state") == "running":
                break
        if not after:
            return False, "更新后查不到容器"
        if after.get("state") != "running":
            return False, "容器状态异常（%s）" % (after.get("status") or "未知")
        for _ in range(4):
            after = self._live(ik, name, after)
            img = str(after.get("image") or "")
            if ":" in img.rsplit("/", 1)[-1] and A.tag_matches(
                    A.split_image(img)[2], want_tag):
                return True, after.get("status") or "running"
            time.sleep(gap)
        img = str(after.get("image") or "")
        if ":" not in img.rsplit("/", 1)[-1]:
            owner = A.image_owner(ik, name) or {}
            if (str(owner.get("repo") or "") == A.repo_of(img)
                    and A.tag_matches(owner.get("tag"), want_tag)):
                return True, after.get("status") or "running"
            return False, "容器 image 没有 tag，记录也对不上（%s）" % img
        return False, "容器仍声明 %s，没切到 %s" % (A.split_image(img)[2], want_tag)

    def _hoist_latest(self, job, ik, ctx, c, insp, repo, ns, iname, new_tag,
                      target_cfg, upstream_src, pull_t):
        """爱快拒绝重拉 latest 时，绕道把最新内容搬进本地。

        爱快判断「要不要下载」只看**同名同 tag 的本地记录在不在**，不比对内容：
        只要 ``repo:latest`` 这条记录还在，install 就一律回「已存在相同内容」，
        哪怕它是半年前的镜像。于是 latest 容器一旦落后就再也刷不新。

        可行路径（每一步都在真机上验证过）：
          1. 在上游 tag 列表里找一个**内容等于 latest 内容**的纯版本号 tag，拉它；
          2. 把容器切到这个版本号 tag（内容已经是最新的，服务不降级）；
          3. 删掉旧的 ``repo:latest`` 记录（此时已无容器占用它）；
          4. 重新 install latest —— 同名记录不在，爱快这才真的下载；
          5. 把容器切回 latest。

        任何一步失败就停下并如实报告。最坏结果是容器停在那个版本号 tag 上 ——
        内容一样新，只是不再「跟随 latest」，服务不受影响。

        返回 ``(ok, message)``。
        """
        name = c["name"]
        self.intent_stage(job.id, name, "hoist-find-version-tag", kind="hoist")
        job.log("⚠ %s 本地 %s:%s 的内容落后于上游，而爱快拒绝重新拉取"
                "（它只按「同名同 tag 的记录在不在」判断，不比对内容）"
                % (name, iname, new_tag), level="warn")
        job.log("   → 改为「搬运」：拉一个内容相同的版本号 tag，把容器切过去、删掉旧的 "
                "%s 记录，再重新拉 %s 并切回来" % (new_tag, new_tag))

        # 1. 找同内容的版本号 tag
        job.step("download", "running", "寻找内容相同的版本号 tag")
        try:
            regs = A.resolve_registries(ik, self.cfg, job.log)
            vt, vreg = A.find_version_tag(regs, repo, target_cfg, ctx,
                                          self.cfg["timeout"], skip=(new_tag,))
        except Exception as e:                              # noqa: BLE001
            vt, vreg = "", ""
            job.log("查询上游 tag 列表失败：%s" % e, level="warn")
        if not vt:
            job.step("download", "failed", "上游没有内容相同的版本号 tag")
            job.step("update", "skipped", "未改动容器")
            job.step("verify", "skipped", "容器保持原状")
            job.log("❌ 找不到与 %s 内容相同的版本号 tag（上游可能只推 latest，"
                    "也可能加速源不提供 tag 列表），没法搬运。\n"
                    "   请到爱快后台「Docker → 本地镜像」删掉 %s 这条记录后重试；"
                    "或者用「指定版本」填一个明确的版本号 tag。"
                    % (new_tag, iname), level="error")
            return False, "找不到可用的版本号 tag"
        job.log("✓ 找到 %s:%s，内容与 %s:%s 相同（命中 %s），开始搬运"
                % (repo, vt, repo, new_tag, vreg or upstream_src or "上游"))

        self.intent_stage(job.id, name, "hoist-pull-version-tag")
        # 2. 拉这个版本号 tag（它是独立记录，爱快会真的下载）
        job.step("download", "running", "拉取 %s:%s" % (iname, vt))
        # 本地可能已经有这条记录：上一轮搬运失败留下的「下载失败」残留（id 为 0 / 内容对不上），
        # 或者是内容不同的一份旧镜像。两者都会让爱快回「已存在相同内容」而拒拉，
        # 于是重试永远原地踏步（真机实测踩到：上一轮被中断 → 残留 id=0 → 再拉被拒）。
        # 先清掉这条对不上的记录，再拉。
        _cur_vt = str((A.exact_image(ik, repo, vt) or {}).get("id") or "")
        if _cur_vt and not A.same_content(_cur_vt, target_cfg):
            job.log("本地已有 %s:%s 的记录，但内容对不上（%s）—— 先删掉这条残留再重新拉"
                    % (iname, vt, A.norm_digest(_cur_vt)[:12] or "无内容(id=0)"),
                    level="warn")
            _okd, _detail = A.del_local_image(ik, repo, vt)
            if not _okd:
                job.step("download", "failed", "清不掉 %s 的旧记录" % vt)
                job.step("update", "skipped", "未改动容器")
                job.step("verify", "skipped", "容器保持原状")
                job.log("❌ %s。搬运要用的 %s:%s 记录清不掉，没法重新拉取。\n"
                        "   请到爱快后台「Docker → 本地镜像」手动删掉它后重试。"
                        % (_detail, iname, vt), level="error")
                return False, "清不掉搬运用的旧记录"
        since = int(time.time())
        try:
            ik.call("docker_image", "install",
                    {"name": iname, "tag": vt, "image_logo": c.get("image_logo", ""),
                     "namespace": ns})
        except A.IKuaiError as e:
            if not A.is_already_exists(e):
                job.step("download", "failed", "拉取 %s:%s 失败" % (iname, vt))
                job.step("update", "skipped", "未改动容器")
                job.step("verify", "skipped", "容器保持原状")
                job.log("❌ 拉取 %s:%s 失败：%s" % (iname, vt, e), level="error")
                return False, "拉取版本号 tag 失败"
        done, note = A.wait_for_image(ik, repo, vt, since, pull_t, ctx)
        if not done:
            msg = note if isinstance(note, str) else "超时"
            job.step("download", "failed", "搬运用的 %s 未就绪" % vt)
            job.step("update", "skipped", "未改动容器")
            job.step("verify", "skipped", "容器保持原状")
            job.log("❌ %s:%s 未在 %ds 内落地（%s）。容器没动，仍是原来的 %s。"
                    % (iname, vt, pull_t, msg or "超时", new_tag), level="error")
            job.log("   若镜像较大或加速源慢，可在「设置」里把下载超时调大后重试。",
                    level="warn")
            return False, "搬运用的镜像没下载完"
        sig_vt = A.image_signature(ik, repo, vt)
        if not A.same_content(sig_vt, target_cfg):
            # 落地内容对不上就停：把容器切到一份内容不明的镜像，比停在旧版更糟。
            job.step("download", "failed", "落地内容与上游不一致")
            job.step("update", "skipped", "未改动容器")
            job.step("verify", "skipped", "容器保持原状")
            job.log("❌ %s:%s 落地后的内容指纹（%s）与上游 %s（%s）对不上，"
                    "多半是加速源缓存滞后。搬运停下，容器未改动；"
                    "稍后重试或换加速源后再更新。"
                    % (iname, vt, A.norm_digest(sig_vt)[:12] or "无内容",
                       new_tag, A.norm_digest(target_cfg)[:12]), level="error")
            return False, "搬运用的镜像落地内容与上游不一致"
        job.step("download", "done", "已备好 %s:%s" % (iname, vt))

        # 3. 容器临时切到版本号 tag
        job.step("update", "running", "临时切到 %s:%s" % (iname, vt))
        # 用**当前**容器重新拼 payload：这份快照要带着最新 id，后面第 6 步同理
        _c_now = self._live(ik, name, c)
        try:
            _insp_now = A.get_inspect(ik, _c_now.get("id"))
            p_vt, _ = A.container_payload(_c_now, _insp_now, tag=vt)
            p_back, _ = A.container_payload(_c_now, _insp_now)   # 原 tag，用来兜底重建
        except Exception as e:                              # noqa: BLE001
            job.step("update", "failed", "重读容器配置失败")
            job.step("verify", "skipped", "未改动容器")
            job.log("❌ %s 搬运前重读配置失败（%s），为避免用残缺配置重建，"
                    "搬运停下、容器保持原状" % (name, e), level="error")
            return False, "重读容器配置失败"
        self.intent_stage(job.id, name, "hoist-switch-to-version", snapshot=p_back)
        _upd_ok, _upd_why = self._update_container(job, ik, p_vt, p_back, vt)
        if not _upd_ok:
            job.step("update", "failed", "没能临时切到 %s" % vt)
            job.step("verify", "failed", _upd_why)
            job.log("❌ %s %s。搬运停下，latest 还没修好" % (name, _upd_why),
                    level="error")
            return False, _upd_why
        ok_vt, why = self._wait_running(ik, name, vt)
        if not ok_vt:
            job.step("update", "failed", "没能临时切到 %s" % vt)
            restored = restore_container(ik, job, p_back)
            job.step("verify", "skipped",
                     "已按原配置重建" if restored else "容器可能停在 %s" % vt)
            job.log("❌ 容器没能切到 %s:%s（%s）。搬运在第一步就停下了，latest 还没修好%s"
                    % (iname, vt, why,
                       "；容器已按原配置（%s）重建，服务不受影响" % p_back.get("image")
                       if restored else "，而且重建也失败了 —— 请到爱快后台处理"),
                    level="error")
            return False, why

        # 已切到版本号 tag：安全重建点从此是 vt payload（latest 记录马上要删）
        self.intent_stage(job.id, name, "hoist-on-version-tag", snapshot=p_vt)
        # 4. 删掉旧的 latest 记录（此刻没有容器占用它）
        job.log("容器已临时切到 %s:%s，现在删掉本地旧的 %s 记录" % (iname, vt, new_tag))
        okd, detail = A.del_local_image(ik, repo, new_tag)
        if not okd:
            job.step("update", "failed", "删不掉旧的 %s 记录" % new_tag)
            job.step("verify", "skipped", "容器停在 %s" % vt)
            job.log("❌ %s。容器现在跑 %s:%s（内容已是最新，服务正常），但 latest 的"
                    "旧记录还在，最新内容仍无法「跟随 latest」。\n"
                    "   请到爱快后台「Docker → 本地镜像」手动删掉 %s 后重试。"
                    % (detail, iname, vt, iname), level="error")
            self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                              note="删不掉旧 latest 记录，容器停在 %s" % vt)
            return False, "删除旧记录失败"

        self.intent_stage(job.id, name, "hoist-repull-latest")
        # 5. 重新拉 latest —— 同名记录已不在，这次会真的下载
        job.step("download", "running", "重新拉取 %s:%s" % (iname, new_tag))
        since2 = int(time.time())
        try:
            ik.call("docker_image", "install",
                    {"name": iname, "tag": new_tag, "image_logo": c.get("image_logo", ""),
                     "namespace": ns})
        except A.IKuaiError as e:
            if A.is_already_exists(e):
                job.log("⚠ 爱快仍认为 %s 已存在（旧记录可能没删干净）" % new_tag,
                        level="warn")
            else:
                job.step("download", "failed", "重新拉取失败")
                job.step("verify", "skipped", "容器停在 %s" % vt)
                job.log("❌ 重新拉取 %s:%s 失败：%s。容器现在跑 %s:%s，内容已是最新，"
                        "服务正常；latest 的旧记录已删，请重试一次更新。"
                        % (iname, new_tag, e, iname, vt), level="error")
                self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                                  note="重新拉取 latest 失败，容器停在 %s" % vt)
                return False, "重新拉取 latest 失败"
        done2, note2 = A.wait_for_image(ik, repo, new_tag, since2, pull_t, ctx)
        sig_lt = A.image_signature(ik, repo, new_tag)
        if not done2:
            job.step("download", "failed", "latest 未就绪")
            job.step("verify", "skipped", "容器停在 %s" % vt)
            job.log("❌ 重新拉取 %s:%s 未在 %ds 内落地（%s）。容器现在跑 %s:%s，"
                    "内容已是最新，服务正常；latest 记录已重置，重跑一次更新即可跟上。"
                    % (iname, new_tag, pull_t, note2 if isinstance(note2, str) else "超时",
                       iname, vt), level="error")
            self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                              note="重新拉取 latest 未完成，容器停在 %s" % vt)
            return False, "重新拉取 latest 未完成"
        if not A.same_content(sig_lt, target_cfg):
            job.step("download", "failed", "latest 落地内容与上游不一致")
            job.step("verify", "skipped", "容器停在 %s" % vt)
            job.log("❌ 新落地的 %s 内容指纹（%s）与上游（%s）不一致，"
                    "多半命中了缓存不同步的加速源。不切回 latest —— "
                    "容器继续跑 %s:%s，内容已是最新、服务正常；"
                    "稍后重试一次更新即可跟上 latest。"
                    % (new_tag, A.norm_digest(sig_lt)[:12] or "无内容",
                       A.norm_digest(target_cfg)[:12], iname, vt), level="error")
            self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                              note="latest 落地内容不一致，容器停在 %s" % vt)
            return False, "latest 落地内容与上游不一致"
        job.step("download", "done", "%s:%s 已就绪" % (iname, new_tag))

        # 6. 容器切回 latest
        job.step("update", "running", "切回 %s:%s" % (iname, new_tag))
        # 🔴 必须重读容器：第 3 步的 update 已经重建过容器，id 变了。
        # 拿旧 id 下发，爱快回 Success 却什么都不做（实测），容器会停在版本号 tag 上。
        _c_now2 = self._live(ik, name, c)
        try:
            _insp2 = A.get_inspect(ik, _c_now2.get("id"))
            p_lt, _ = A.container_payload(_c_now2, _insp2, tag=new_tag)
            p_back2, _ = A.container_payload(_c_now2, _insp2, tag=vt)
        except Exception as e:                              # noqa: BLE001
            job.step("update", "failed", "重读容器配置失败")
            job.step("verify", "skipped", "容器停在 %s" % vt)
            job.log("❌ %s 切回前重读配置失败（%s）。容器继续跑 %s:%s，"
                    "内容已是最新、服务正常；稍后重试一次更新即可跟上 latest。"
                    % (name, e, iname, vt), level="error")
            self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                              note="切回前重读配置失败，容器停在 %s" % vt)
            return False, "重读容器配置失败"
        self.intent_stage(job.id, name, "hoist-switch-back", snapshot=p_back2)
        _upd_ok, _upd_why = self._update_container(job, ik, p_lt, p_back2, new_tag)
        if not _upd_ok:
            job.step("update", "failed", "没能切回 %s" % new_tag)
            job.step("verify", "failed", _upd_why)
            job.log("❌ %s %s。镜像内容已经是最新的了（%s:%s 与 %s 内容相同）"
                    % (name, _upd_why, iname, vt, new_tag), level="error")
            self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                              note="没能切回 %s，容器停在 %s" % (new_tag, vt))
            return False, _upd_why
        ok_lt, why_lt = self._wait_running(ik, name, new_tag)
        if not ok_lt:
            job.step("update", "failed", "没能切回 %s" % new_tag)
            restored2 = restore_container(ik, job, p_back2)
            job.step("verify", "failed", why_lt)
            job.log("❌ 容器没能切回 %s:%s（%s）%s。镜像内容已经是最新的了（%s:%s 与 "
                    "%s 内容相同）%s"
                    % (iname, new_tag, why_lt,
                       "，已按 %s:%s 重建" % (iname, vt) if restored2 else "",
                       iname, vt, new_tag,
                       "" if restored2 else "，而且重建也失败了 —— 请到爱快后台处理"),
                    level="error")
            self.intent_stage(job.id, name, "attention:hoist-on-version-tag",
                              note="没能切回 %s（%s）" % (new_tag, why_lt))
            return False, why_lt

        job.step("update", "done", "已切回 %s:%s" % (iname, new_tag))
        job.step("verify", "done", "搬运完成 · %s" % new_tag)
        # 别承诺「临时记录还在、可当回滚点」—— 爱快会把**同内容的多标签并成一条**
        # 记录（实测落成 ``tag="latest,v1.19.33"``），根本没有独立的临时记录；
        # 删这条是连 latest 一起删。如实说清楚。
        _ow = A.image_owner(ik, name) or {}
        job.log("✅ 搬运完成：%s 现在跑 %s:%s，内容为上游最新（%s）。\n"
                "   本地记录：%s 的 tag 是 %r —— 爱快把内容相同的多个标签并成了**一条**记录，"
                "所以没有「独立的临时记录」可单独清掉（删它等于连 %s 一起删）。\n"
                "   要回滚：把容器镜像改成 %s:%s 即可（内容还是这份最新的，只是标签不同）。"
                % (name, iname, new_tag, A.norm_digest(target_cfg)[:12],
                   _ow.get("name") or iname, _ow.get("tag") or new_tag,
                   new_tag, iname, vt))
        return True, "已搬运到最新内容"

    # -- IPAM 顺带检测（中-8）----------------------------------------
    def _ipam_scan(self, job, ik, containers):
        """检测时顺带查 IPAM 孤儿嫌疑：网络成员数 > 实际容器数、
        固定 IP 容器卡 Created、状态里出现 Address already in use。
        只标记+提示，不自动处置（清孤儿只能重建网络，见 docs）。"""
        for c in containers:
            status = str(c.get("status") or "")
            if "Address already in use" in status:
                self.ipam_mark(c.get("name") or "?", "address_in_use",
                               network=c.get("interface") or "",
                               ip=c.get("ipaddr") or "",
                               context="容器状态：%s" % status)
                job.log("⚠ %s 状态含 Address already in use（IP %s）—— "
                        "多半是 IPAM 孤儿端点，已写持久标记，概览会持续提示；"
                        "处置见 docs/ipam-endpoint-ghost.md"
                        % (c.get("name"), c.get("ipaddr") or "未知"),
                        level="warn")
            elif c.get("state") == "created" and c.get("ipaddr"):
                self.ipam_mark(c.get("name") or "?", "created_fixed_ip",
                               network=c.get("interface") or "",
                               ip=c.get("ipaddr") or "",
                               context="检测时容器卡 Created（%s）" % status)
                job.log("⚠ %s 卡在 Created 且配了固定 IP %s —— IPAM 孤儿"
                        "嫌疑，已写持久标记" % (c.get("name"), c.get("ipaddr")),
                        level="warn")
        try:
            res = ik.call("docker_network", "show", {"TYPE": "data"})
            networks = (res.get("results") or {}).get("data") or []
        except Exception as e:                              # noqa: BLE001
            job.log("读网络清单失败（%s），本轮跳过网络成员比对" % e,
                    level="debug")
            return
        for net in networks:
            members = net.get("containers")
            if isinstance(members, dict):
                members = list(members.values())
            if not isinstance(members, list):
                continue
            actual = [c for c in containers
                      if (c.get("interface") or "") == (net.get("name") or "")]
            if len(members) > len(actual):
                self.ipam_mark("", "network_members",
                               network=net.get("name") or "", ip="",
                               context="网络成员 %d 个 > 实际挂该网络的容器 "
                                       "%d 个，多出的多半是孤儿端点"
                                       % (len(members), len(actual)))
                job.log("⚠ 网络 %s 成员 %d 个 > 实际容器 %d 个 —— 有孤儿"
                        "端点嫌疑，已写持久标记（处置：重建这张网络，"
                        "见 docs/ipam-endpoint-ghost.md）"
                        % (net.get("name"), len(members), len(actual)),
                        level="warn")

    # -- 版本检测流程 ----------------------------------------------
    def _run_check(self, job, ctx):
        cfg = self.cfg
        job.step("login", "running", "正在登录")
        ik = A.IKuai(cfg, ctx)
        ik.login()
        job.step("login", "done", "会话已建立")

        job.step("read", "running", "读取容器与本地镜像")
        cs = A.get_containers(ik)
        local = A.LocalImages(A.get_local_images(ik))
        job.step("read", "done", "%d 个容器 / %d 个镜像" % (len(cs), len(local)))
        self._ipam_scan(job, ik, cs)

        # 本次检测范围：targets 非空 = 只查选中的（定时任务选了目标时）；
        # 为空 = 全部。自动检测再叠加豁免名单（job.check_exclude，后端快照）。
        targets = [str(t) for t in (job.targets or []) if str(t).strip()]
        if targets:
            by_name = {c["name"]: c for c in cs}
            missing = [n for n in targets if n not in by_name]
            if missing:
                job.log("目标容器不存在，已忽略：%s" % "、".join(missing), level="warn")
            selected = [by_name[n] for n in targets if n in by_name]
        else:
            selected = list(cs)
        exclude = set(job.check_exclude or [])
        skipped_names = [c["name"] for c in selected if c["name"] in exclude]

        # 先把要查的镜像去重列出来。顺序 = 容器顺序，结果也按这个顺序落 ——
        # 并发查询只影响快慢，不影响页面上看到的行序和日志顺序。
        # 共用同一镜像时：只要还有一个没豁免的容器在用，就必须查（结果归它）；
        # 全部使用者都豁免才整图跳过。
        plans, plan_by_key, skipped_results = [], {}, []
        for c in selected:
            image = c.get("image") or ""
            repo, tag = A.repo_of(image), A.split_image(image)[2]
            key = "%s:%s" % (repo, tag)
            if c["name"] in exclude:
                if key not in plan_by_key and not any(
                        r["image"] == key for r in skipped_results):
                    skipped_results.append({
                        "container": c["name"], "image": key, "local": "—",
                        "status": "skipped", "digest": "", "registry": "",
                        "pinned": "", "local_id": "", "upstream_id": "",
                        "basis": "excluded", "newer_tag": ""})
                continue
            if key in plan_by_key:
                continue
            img = local.find(repo, tag)
            local_ts, _src = local.pulled_at(img)
            plan = {
                "container": c["name"], "repo": repo, "tag": tag, "key": key,
                "local": local_ts or "—",
                # 本地镜像是「哪一份内容」的唯一依据：爱快记录的镜像 ID 就是
                # config blob 的 sha256，和上游 amd64 子清单里的 config.digest 同层。
                "local_sig": str((img or {}).get("id") or ""),
            }
            plans.append(plan)
            plan_by_key[key] = plan
            # 之前因豁免记下的 skipped 若被同镜像的非豁免容器覆盖，就不再算跳过
            skipped_results = [r for r in skipped_results if r["image"] != key]

        job.step("query", "running", "查询上游内容指纹")
        if skipped_names:
            job.log("豁免名单跳过自动检测：%s" % "、".join(skipped_names))
        if not plans:
            # 全部豁免（或无目标）：正常完成，不解析加速源、不打 registry。
            job.step("query", "done",
                     "全部 %d 个容器已豁免跳过" % len(skipped_names) if skipped_names
                     else "没有需要检测的容器")
            job.emit("check_result", results=skipped_results)
            self._save_last_check(skipped_results)
            msg = ("已跳过 %d 个豁免容器，未检测" % len(skipped_names)
                   if skipped_names else "没有需要检测的容器")
            job.log("检测完成，" + msg)
            return True, msg
        # 用爱快自己配置的加速源去查，保证「检测的源」和「拉取的源」一致
        registries = A.resolve_registries(ik, cfg, job.log)
        job.log("查询上游用的加速源（来自爱快 Docker 服务设置）：%s" % "、".join(registries))
        cooling = [r for r in registries if A.source_cooling(r)]
        if cooling:
            job.log("加速源冷却中（上一轮刚失败过，本轮排到最后）：%s"
                    % "、".join(cooling), level="warn")

        probed = self._probe_upstream(plans, registries, cfg, job)
        results = []
        for p in plans:
            key, tag, repo = p["key"], p["tag"], p["repo"]
            local_sig = p["local_sig"]
            hit = probed.get(key) or {}
            # 并发时每个镜像的调试行先在各自线程里攒着，这里按顺序补发，
            # 否则「调试详情」里几条镜像的记录会互相穿插，看不懂。
            for level, line in hit.get("lines") or []:
                job.log(line, level=level)
            item = {"container": p["container"], "image": key, "local": p["local"],
                    "status": "unknown", "digest": "", "registry": "", "pinned": "",
                    "local_id": A.norm_digest(local_sig)[:12],
                    "upstream_id": "", "basis": "",
                    "newer_tag": hit.get("newer_tag") or ""}
            err = hit.get("error") or ""
            if err:
                item["status"] = "failed"
                item["digest"] = err.splitlines()[0][:60]
                job.log("✗ 查询 %s 失败：%s" % (key, item["digest"]), level="error")
                results.append(item)
                continue
            digest = hit.get("digest") or ""
            up_cfg = hit.get("up_cfg") or ""
            reg = hit.get("reg") or ""
            item["digest"], item["registry"] = digest[:19], reg
            item["upstream_id"] = A.norm_digest(up_cfg)[:12]
            item["status"], item["basis"] = self._judge(local_sig, up_cfg, digest, key)
            if hit.get("pinned") in ("ahead", "stuck"):
                item["pinned"] = hit["pinned"]
            if not item["pinned"] and A.is_version_tag(tag):
                # 本地兜底：latest 记录与当前版本号记录同内容（合并记录
                # tag="1.37.3,latest" 也命中）→ 同样是「内容等于 latest
                # 却没跟随」，上游 config 查不到时靠它识别。
                _lt = local.find(repo, "latest")
                # find 带同仓库认领回退，必须确认这条记录真的挂着 latest
                if (_lt and A.tag_matches(_lt.get("tag"), "latest")
                        and A.same_content(local_sig, _lt.get("id"))):
                    item["pinned"] = "stuck"
            # 逐个镜像都记一行，并带上命中的加速源 —— 事后回看历史时，
            # 「查到的是哪个源的什么结果」比只看到一句「检测完成」有用得多。
            st = item["status"]
            if st == "newer":
                job.log("⬆ %s 上游有新版本（本地镜像 %s ≠ 上游 amd64 内容 %s，命中 %s）"
                        % (key, item["local_id"] or "?", item["upstream_id"] or "?",
                           reg), level="warn")
            elif st == "latest":
                job.log("✓ %s 已是最新（本地镜像 %s == 上游 amd64 内容，命中 %s）"
                        % (key, item["local_id"], reg))
            elif st == "unknown":
                if item["basis"] == "digest":
                    job.log("· %s 取不到上游内容指纹，只能按清单 digest 记基准"
                            "（命中 %s）" % (key, reg), level="warn")
                else:
                    job.log("· %s 首次检测，已记下上游指纹 %s（命中 %s）"
                            % (key, item["upstream_id"] or digest[:19], reg))
            if item["newer_tag"]:
                job.log("⬆ %s 现在锁在 %s，上游同一条版本线已经有 %s —— 可以点行内"
                        "「升到 %s」直接切过去（锁定状态下不会动它）"
                        % (key, tag, item["newer_tag"], item["newer_tag"]), level="warn")
            if item["pinned"] == "ahead":
                job.log("⚑ %s 锁定在 %s，但 %s:latest 已更新"
                        "（可用行内「指定版本」填 latest 切回跟随）"
                        % (key, tag, repo), level="warn")
            if item["pinned"] == "stuck":
                job.log("⚑ %s 停在版本号 tag %s，内容与 latest 相同却没有"
                        "跟随 latest（多半是搬运半途停下的）—— 内容虽新，"
                        "但以后 latest 再更新它不会跟上。请切回 latest"
                        "（概览「切到 latest」或行内「指定版本」填 latest）"
                        % (key, tag), level="warn")
            # ⚠️ 只有「确认已是最新」才刷新基准。
            # 旧代码这里无条件覆盖，于是「有新版本」只活一个检测周期 ——
            # 下次检测拿新 digest 跟自己比当然相等，报告自我消化掉，
            # 用户看到的就是「明明有新版本却说已是最新」（线上踩过）。
            if st != "newer":
                self._remember_digest(key, digest, reg)
            results.append(item)
        checked = len(results)
        results = results + skipped_results
        job.step("query", "done", "共检查 %d 个镜像%s"
                 % (checked, ("，跳过 %d 个豁免容器" % len(skipped_names))
                    if skipped_names else ""))
        job.emit("check_result", results=results)
        self._save_last_check(results)
        newer = [r["container"] for r in results
                 if r["status"] == "newer" or r.get("newer_tag")]
        pinned = [r["container"] for r in results if r.get("pinned") == "ahead"]
        stuck = [r["container"] for r in results if r.get("pinned") == "stuck"]
        job.log("检测完成，%d 个镜像有新版%s"
                % (len(newer), ("：" + "、".join(newer)) if newer else ""))
        if pinned:
            job.log("另有 %d 个容器锁定在固定版本 tag，latest 已更新：%s"
                    % (len(pinned), "、".join(pinned)), level="warn")
        if stuck:
            job.log("另有 %d 个容器停在版本号 tag、内容等于 latest 却未跟随，"
                    "请切回 latest：%s" % (len(stuck), "、".join(stuck)),
                    level="warn")
        return True, "已检查 %d 个镜像%s" % (
            checked, ("，跳过 %d 个豁免容器" % len(skipped_names))
            if skipped_names else "")

    # -- 上游并发查询 ----------------------------------------------
    def _probe_upstream(self, plans, registries, cfg, job):
        """并发查上游，返回 ``{repo:tag: {digest, up_cfg, reg, pinned, error, lines}}``。

        为什么要并发：检测是「一个镜像 × 一条加速源回退链」，串行时每个镜像都要
        挨个等（实测 7 个镜像 118 秒，其中 104 秒耗在一个握不上手的坏源上）。
        这些查询是纯 HTTP、彼此不依赖，4 路并发后总耗时接近「最慢那一个」。

        每个镜像的调试日志先在各自线程里攒着，交给调用方按顺序补发 —— 直接在线程
        里 log 会让「调试详情」里的几行互相穿插。
        """
        out = {}
        if not plans:
            return out
        workers = max(1, min(CHECK_WORKERS, len(plans)))
        job.log("并发查询 %d 个镜像（%d 路）…" % (len(plans), workers))
        latest_lock = threading.Lock()
        latest_cache = {}          # repo → latest digest，避免同一仓库重复查
        tags_cache = {}            # repo → 上游 tag 列表
        extra_notes = []

        def tags_of(repo):
            """上游 tag 列表（同一仓库只查一次）。

            锁在版本号 tag 上的容器，同 tag 的内容永远不变，只比对 digest 会
            永远得出「已是最新」。要知道有没有新版，就得看这个仓库还有没有
            更高的版本号 —— 这正是 newest_tag 要做的事。
            """
            with latest_lock:
                if repo in tags_cache:
                    return tags_cache[repo]
            try:
                tags, _reg = A.remote_tags(registries, repo, None, cfg["timeout"])
            except Exception as e:                              # noqa: BLE001
                tags = []
                with latest_lock:
                    extra_notes.append("· 读 %s 的 tag 列表失败：%s" % (repo, e))
            with latest_lock:
                tags_cache[repo] = tags
            return tags

        def latest_of(repo):
            """返回 (manifest digest, config digest)。config 用来识别
            「停在版本号 tag、内容却等于 latest」（搬运半途的静默卡死）。"""
            with latest_lock:
                if repo in latest_cache:
                    return latest_cache[repo]
            try:
                man, up_cfg, _reg = A.remote_platform_digest(
                    registries, repo, "latest", None, cfg["timeout"])
                val = (man, up_cfg)
            except Exception as e:                              # noqa: BLE001
                val = ("", "")
                with latest_lock:
                    extra_notes.append("· 查询 %s:latest 失败：%s" % (repo, e))
            with latest_lock:
                latest_cache[repo] = val
            return val

        def probe(p):
            lines = []
            line_ctx = A.Ctx(logger=lambda m, level="info": lines.append((level, str(m))),
                             verbose=True)
            hit = {"lines": lines, "digest": "", "up_cfg": "", "reg": "",
                   "pinned": "", "newer_tag": "", "error": ""}
            try:
                digest, up_cfg, reg = A.remote_platform_digest(
                    registries, p["repo"], p["tag"], line_ctx, cfg["timeout"])
                hit.update(digest=digest, up_cfg=up_cfg, reg=reg)
                # 容器锁在具体版本号 tag 上时（如 vaultwarden/server:1.37.3），该 tag 的
                # 上游内容是固定的，上面必然得出「latest」。但那不等于没有新版 ——
                # 该仓库的 latest 可能早就走远了。额外查一次 latest 作对比，把
                # 「锁着、但上游已经前进」这件事显式暴露出来，否则用户看到的就是
                # 「Docker Hub 明明有新版，idocker 却说已是最新」（实测踩过）。
                if A.is_version_tag(p["tag"]):
                    lv, lv_cfg = latest_of(p["repo"])
                    # 高-3 至少项：版本号 tag 且内容等于 latest 且未跟随 ——
                    # 搬运失败停在版本号 tag 就是这形态，内容最新、检测说
                    # 「已是最新」，但永远不会再跟随 latest。必须显式提示切回。
                    # 本地 latest 记录同内容也算（上游查不到 config 时的兜底，
                    # 由调用方用本地记录核对，见 _run_check）。
                    # latest 清单已前进 → ahead 优先（处置同为切回，
                    # 但文案要说清 latest 已经更新）；清单没动而内容
                    # 相等 → stuck（纯粹的未跟随）。
                    if lv and lv != digest:
                        hit["pinned"] = "ahead"
                    elif lv_cfg and A.same_content(p["local_sig"], lv_cfg):
                        hit["pinned"] = "stuck"
                # 不限于「纯版本号」：v3.4.0_xiaojv_waf 这种带后缀的也算一条版本线，
                # 只要前缀/后缀相同就能比大小（1.37.5-alpine 与 1.37.5 不会互相误判）。
                if A.version_shape(p["tag"]):
                    nt = A.newest_tag(tags_of(p["repo"]), p["tag"])
                    if nt:
                        hit["newer_tag"] = nt
            except Exception as e:                              # noqa: BLE001
                hit["error"] = str(e)
            return hit

        with futures.ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="idocker-check") as ex:
            submitted = [(p, ex.submit(probe, p)) for p in plans]
            for p, fut in submitted:
                try:
                    out[p["key"]] = fut.result()
                except Exception as e:                          # noqa: BLE001
                    out[p["key"]] = {"lines": [], "digest": "", "up_cfg": "", "reg": "",
                                     "pinned": "",
                                     "error": "%s: %s" % (type(e).__name__, e)}
        for note in extra_notes:
            job.log(note, level="debug")
        return out

    # -- 上次检测结果（页面刷新后仍能显示上游状态）--------------------
    def _last_check_path(self):
        return os.path.join(self.data_dir, "last_check.json")

    def _save_last_check(self, results):
        # 合并而不是整表覆盖：自动检测跳过的豁免容器、或本次没选中的容器，
        # 要保留上次（可能是手动）检测结论，不能被一轮自动检测抹掉。
        # skipped 结果本身不落盘覆盖，只更新 checked_at（autocheck 新鲜度）。
        with _persist_lock:
            items = dict((self.last_check() or {}).get("items") or {})
            for r in results:
                if r.get("status") == "skipped":
                    continue
                items[r["image"]] = {"status": r["status"], "digest": r.get("digest", ""),
                                     "registry": r.get("registry", ""), "local": r.get("local", ""),
                                     "pinned": r.get("pinned", ""),
                                     "newer_tag": r.get("newer_tag", ""),
                                     "local_id": r.get("local_id", ""),
                                     "upstream_id": r.get("upstream_id", ""),
                                     "basis": r.get("basis", "")}
            payload = {"checked_at": time.time(),
                       "at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "items": items}
            try:
                self._atomic_write_json(self._last_check_path(), payload)
            except Exception as e:                            # noqa: BLE001
                _warn("上次检测结果写入失败：%s" % e)

    def last_check(self):
        with _persist_lock:
            raw = _load_json(self._last_check_path(), dict)
            if raw is None:
                return {"checked_at": 0, "at_str": "", "items": {}}
            items = raw.get("items")
            if items is None:
                raw["items"] = {}
            elif not isinstance(items, dict):
                _quarantine_corrupt(self._last_check_path(),
                                    "items 不是对象")
                return {"checked_at": 0, "at_str": "", "items": {}}
            return raw

    def _invalidate_last_check(self, key):
        """更新成功后失效 last_check 里对应 repo:tag 条目。

        旧结论（newer/pinned 等）描述的是更新前的本地内容，留着会让概览
        继续报「有新版」误导用户。选择直接删除条目而不是标记 stale：
        前端对缺失条目已有「未检测」口径，stale 是它不认识的新状态。
        只删目标 repo:tag —— 旧 tag 条目可能还归同镜像的其他容器用。
        条目不存在时不写盘，避免无谓地动 checked_at 新鲜度。
        """
        if not key:
            return
        with _persist_lock:
            data = self.last_check()
            items = dict(data.get("items") or {})
            if key not in items:
                return
            del items[key]
            payload = {"checked_at": data.get("checked_at") or 0,
                       "at_str": data.get("at_str") or "",
                       "items": items}
            try:
                self._atomic_write_json(self._last_check_path(), payload)
            except Exception as e:                            # noqa: BLE001
                _warn("失效上次检测结果失败（%s）：%s" % (key, e))

    # -- digest 记忆 -------------------------------------------------
    def _judge(self, local_sig, up_cfg, upstream, key):
        """判定「本地这份镜像 vs 上游」，返回 ``(status, basis)``。

        ``basis`` 说明这个结论有多硬：

        - ``sig``    —— 拿本地镜像 ID 和上游 amd64 子清单的 ``config.digest`` 直接
          比。这是唯一可信的口径：爱快说「已存在相同内容」时压根没比对过内容，
          拿它当判据就会「永远已是最新」（mihomo 线上事故）。
        - ``digest`` —— 源没给清单正文、取不到 config digest，只好退回「上游清单
          digest 有没有变」。能发现上游动过，但不能确认本地真的落后。
        - ``first``  —— 首次检测、什么都没有，无从判断。
        """
        if A.norm_digest(local_sig) and A.norm_digest(up_cfg):
            return ("latest" if A.same_content(local_sig, up_cfg) else "newer"), "sig"
        old = self._seen_digest(key)
        if old is None:
            return "unknown", "first"
        return ("newer" if old != upstream else "latest"), "digest"

    def _state_path(self):
        return os.path.join(self.data_dir, "state.json")

    def _load_state(self):
        with _persist_lock:
            return _load_json(self._state_path(), dict) or {}

    def _seen_digest(self, key):
        entry = self._load_state().get(key)
        return entry.get("digest") if isinstance(entry, dict) else None

    def _remember_if_known(self, key, digest, reg):
        """只有确认本地内容已等于上游时才写回基准。

        自动更新靠这个基准判断「上游到底变没变」。失败路径（下载超时、
        删记录失败、内容落后却拉不下来）绝不能写：基准被推进到上游新值后，
        退回 manifest 基准判定时会判「已最新」跳过更新，失败被自我消化。
        调用方只应在成功/确认一致的路径调用这里。
        """
        # 本函数是各更新成功收尾（搬运成功/已是最新/切换验证通过）的
        # 共同落点，顺带失效 last_check 旧结论；digest 为空（没取到
        # 上游指纹但容器已切过去）时旧结论同样已过期，照样失效。
        self._invalidate_last_check(key)
        if digest:
            self._remember_digest(key, digest, reg)

    def _remember_digest(self, key, digest, reg):
        # 整段「读-改-写」必须加锁：check 与 update 可并发，多个标签页也能同时
        # 触发检测。早期无锁实测 30 个线程各写一个 key，落盘只剩 1 条、丢了 29 条。
        with _persist_lock:
            st = self._load_state()
            st[key] = {"digest": digest, "registry": reg,
                       "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            try:
                self._atomic_write_json(self._state_path(), st)
            except Exception as e:                            # noqa: BLE001
                _warn("digest 记忆写入失败：%s" % e)
