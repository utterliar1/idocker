#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""爱快 Docker 管理操作：容器 / 镜像 / 网络 / Compose / 服务设置。

这一层只做两件事：

1. 把前端的意图翻译成爱快 API 的 ``param``；
2. 写操作之后**回读确认**——爱快的写接口是异步的，``update`` / ``add`` 甚至
   直接返回空响应体，回 Success 不等于生效。

业务判断（占用保护、危险操作预览、审计）留在调用方（server.py）。

爱快接口的三个脾气（都是实测踩出来的，改动前先读）：

* 写操作没有「重启容器」这个动作，只能 ``down`` + ``up``；
* ``docker_image del`` 只认「完整 repo 名 + 真实 tag」，对不上会静默回 Success
  却什么都不删 —— 所以删镜像必须回读；
* 容器的 ``state`` 在重建过程中会出现 ``created``，别把它当成「已启动」。
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor

import ikuai_api as A

# 写操作之后等状态稳定：容器重建通常 1~3 秒，慢的（大镜像/健康检查）十几秒
STATE_TIMEOUT = 25
STATE_TICK = 1.0

# 写后回读确认的轮询窗口（中-13）：爱快写接口异步，状态落地要几秒。
# 字段不确定/状态不符时等满窗口再如实报「已下发但未能确认」，不假报成功。
READBACK_TIMEOUT = 10        # compose 回读
SERVICE_READBACK_TIMEOUT = 20  # Docker 服务启停连带全部容器，给久一点
CREATE_READBACK_TIMEOUT = 8  # network_add / compose_create 等落地
READBACK_TICK = 0.5

CONTAINER_ACTIONS = ("start", "stop", "restart", "delete")
COMPOSE_ACTIONS = ("up", "down", "restart", "clean")


class OpError(Exception):
    """管理操作的业务错误（参数不合法、目标不存在、爱快拒绝等）。"""


def _poll_readback(read, timeout):
    """写后回读轮询：反复调用 ``read()`` 直到它返回真值或超时。

    返回 ``(命中值或 None, 最后一次读异常或 None)``。读本身瞬时失败
    （爱快异步期间接口抖动）不立刻判死，记下异常继续轮询；超时后由
    调用方把「未能确认」和异常一起如实报出（中-13）。
    """
    deadline = time.time() + max(0, timeout)
    last_err = None
    while True:
        try:
            hit = read()
            if hit:
                return hit, None
            last_err = None
        except Exception as e:                               # noqa: BLE001
            last_err = e
        if time.time() >= deadline:
            return None, last_err
        time.sleep(min(READBACK_TICK, max(0.0, deadline - time.time())))


# --------------------------------------------------------------------
# 容器
# --------------------------------------------------------------------
def find_container(ik, name):
    for c in A.get_containers(ik):
        if c.get("name") == name:
            return c
    return None


def wait_state(ik, name, want, timeout=STATE_TIMEOUT):
    """等容器进入期望状态，返回 ``(ok, 实际状态)``。

    ``want``：``running`` / ``stopped``（存在且非 running/created）/ ``gone``。

    中-13：``stopped`` **不接受 gone**——容器消失不是「停成功了」，
    旧实现把 gone 当 stopped，restart 时容器没了也会继续 up 并假报。
    消失时返回 ``(False, "gone")``，调用方据此与「仍在运行」区分说明。
    """
    deadline = time.time() + max(0, timeout)
    last = "unknown"
    while True:
        c = find_container(ik, name)
        if c is None:
            last = "gone"
        else:
            last = str(c.get("state") or "unknown")
        if want == "running" and last == "running":
            return True, last
        if want == "stopped" and c is not None and last not in (
                "running", "created", "unknown", "gone"):
            return True, last
        if want == "gone" and c is None:
            return True, last
        if time.time() >= deadline:
            return False, last
        time.sleep(min(STATE_TICK, max(0.0, deadline - time.time())))


def container_action(ik, name, action):
    """启停/重启/删除。返回 ``(ok, 说明)``，失败不抛异常，交给调用方展示。"""
    if action not in CONTAINER_ACTIONS:
        raise OpError("不支持的容器操作：%s" % action)
    c = find_container(ik, name)
    if not c:
        raise OpError("找不到容器 %s" % name)
    cid = c["id"]

    if action == "start":
        ik.call("docker_container", "up", {"id": cid})
        ok, st = wait_state(ik, name, "running")
        if ok:
            return True, "已启动"
        if st == "gone":
            return False, "已下发启动，但回读时容器已消失（gone）——请刷新列表确认"
        return False, "已下发启动，但未能确认（状态仍是 %s）" % st

    if action == "stop":
        ik.call("docker_container", "down", {"id": cid})
        ok, st = wait_state(ik, name, "stopped")
        if ok:
            return True, "已停止"
        if st == "gone":
            # 消失 ≠ 停成功（中-13）：可能是被删/重建中途没了，如实区分
            return False, "已下发停止，但回读时容器已消失（gone），不能确认是正常停止"
        return False, "已下发停止，但未能确认（状态仍是 %s）" % st

    if action == "restart":
        # 爱快没有 restart 动作：先停再起。必须**等 down 确认**再 up
        # （中-13）：旧实现只 sleep 1.5 秒就 up，容器其实没停时 up 是
        # 空操作，却回读到 running 假报「已重启」。
        # 本来就没在运行（exited/created）则无 down 可等，直接 up。
        if str(c.get("state") or "") != "running":
            ik.call("docker_container", "up", {"id": cid})
            ok, st = wait_state(ik, name, "running")
            if ok:
                return True, "已重启（原状态 %s，已启动）" % (c.get("state") or "?")
            if st == "gone":
                return False, "重启失败：已下发启动，但回读时容器消失（gone）"
            return False, "已下发启动，但未能确认运行（状态仍是 %s）" % st
        ik.call("docker_container", "down", {"id": cid})
        ok, st = wait_state(ik, name, "stopped")
        if not ok:
            if st == "gone":
                return False, ("重启失败：停止后容器消失（gone），未再下发启动"
                               "——请刷新列表确认容器是否被删除/重建")
            return False, ("重启未完成：已下发停止，但未能确认停下（状态仍是 %s），"
                           "未再下发启动，避免假报已重启" % st)
        now = find_container(ik, name) or c
        ik.call("docker_container", "up", {"id": now.get("id") or cid})
        ok, st = wait_state(ik, name, "running")
        if ok:
            return True, "已重启"
        if st == "gone":
            return False, "重启失败：已确认停止并下发启动，但回读时容器消失（gone）"
        return False, "已确认停止并下发启动，但未能确认运行（状态仍是 %s）" % st

    # delete：爱快会连容器带网络端点一起删，IP 可能被短暂占用
    ik.call("docker_container", "del", {"id": cid})
    ok, st = wait_state(ik, name, "gone")
    return ok, ("已删除" if ok else "删除后容器仍在（%s）" % st)


def container_detail(ik, name):
    """容器详情：列表字段 + inspect + 实时资源，一次给全。"""
    c = find_container(ik, name)
    if not c:
        raise OpError("找不到容器 %s" % name)
    # 列表接口只给 image（"repo:tag"），前端要 repo / tag 分开用：
    # 上游状态是按 "repo:tag" 做键的，不拆开这里就会显示成「未检测」。
    c["repo"] = A.repo_of(c.get("image"))
    c["tag"] = A.split_image(c.get("image"))[2]
    insp = {}
    try:
        lst = (ik.call("docker_container", "show",
                       {"TYPE": "inspect", "id": c["id"]}).get("results") or {}).get("inspect") or []
        insp = lst[0] if lst else {}
    except Exception:                                        # noqa: BLE001
        insp = {}
    stats = {}
    try:
        stats = (ik.call("docker_container", "show",
                         {"TYPE": "source_used", "id": c["id"]}).get("results") or {}).get("source_used") or {}
    except Exception:                                        # noqa: BLE001
        stats = {}
    return {"container": c, "inspect": insp, "stats": stats,
            "image": A.image_owner(ik, name) or {}}


STAT_WORKERS = 4


def stats_all(ik, names=None):
    """批量取容器实时资源。

    爱快没有「一次给我全部容器 CPU/内存」的接口，只有按 id 查的
    ``docker_container TYPE=source_used``。7 个容器串行要 2 秒左右，
    并发 4 路就够快，也不至于把路由器打满。
    """
    items = A.get_containers(ik)
    if names:
        want = set(names)
        items = [c for c in items if c.get("name") in want]
    out = {}

    def one(c):
        try:
            r = (ik.call("docker_container", "show",
                         {"TYPE": "source_used", "id": c["id"]}).get("results") or {})
            return c.get("name"), r.get("source_used") or {}
        except Exception:                                   # noqa: BLE001
            return c.get("name"), {}

    with ThreadPoolExecutor(max_workers=STAT_WORKERS) as pool:
        for name, st in pool.map(one, items):
            if not name:
                continue
            out[name] = {
                "cpu": st.get("cpu_used") or "",
                "mem": int(st.get("memused") or 0),
                "down": int(st.get("down_speed") or 0),
                "up": int(st.get("up_speed") or 0),
            }
    return out


def container_logs(ik, name, minutes=10, limit=300):
    c = find_container(ik, name)
    if not c:
        raise OpError("找不到容器 %s" % name)
    return A.get_container_logs(ik, c["id"], limit=limit, span=int(minutes) * 60)


# ---- 新建容器 -------------------------------------------------------
# 爱快对**新填**的字符串要按它的表做一次字符替换（不是加密，见 docs/API_REFERENCE.md §7）。
# 从接口读回来再回填的值已经是编码过的，**不能再编码一次**，否则 %20 变 %2520。
_ENCODE = (("%", "%25"), (" ", "%20"), ('"', "%22"), ("`", "%60"), ("$", "%24"),
           ("&", "%26"), (";", "%3B"), ("\\", "%5C"), ("|", "%7C"), ("'", "%27"))


def encode_field(value):
    out = str(value if value is not None else "")
    for raw, enc in _ENCODE:
        out = out.replace(raw, enc)
    return out


def build_create_payload(form):
    """把前端表单变成 ``docker_container add`` 的 param。

    字段与爱快前端表单一一对应；``image`` 必须是 ``repo:tag`` 全名（爱快只认这个），
    单独的 ``tag`` 字段会被忽略 —— 这是「镜像下好了却没切过去」那个 bug 的根因。
    """
    name = str(form.get("name") or "").strip()
    repo = str(form.get("image") or "").strip()
    tag = str(form.get("tag") or "latest").strip() or "latest"
    if not name:
        raise OpError("容器名不能为空")
    if not repo:
        raise OpError("镜像不能为空")
    if ":" in repo.rsplit("/", 1)[-1]:
        raise OpError("镜像请只填仓库名（例如 gdy666/lucky），版本填在 tag 里")
    if repo.startswith("sha256:"):
        raise OpError("镜像是按 digest 固定的，请改填仓库名 + tag")

    def as_int(key, default=0):
        try:
            return int(form.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "name": name,
        "image": "%s:%s" % (repo, tag),
        "tag": tag,
        "interface": str(form.get("interface") or "doc_docker"),
        "ipaddr": str(form.get("ipaddr") or ""),
        "ip6addr": str(form.get("ip6addr") or ""),
        "mounts": encode_field(form.get("mounts") or ""),
        "ports": encode_field(form.get("ports") or ""),
        "env": encode_field(form.get("env") or ""),
        "cmd": encode_field(form.get("cmd") or ""),
        "comment": encode_field(form.get("comment") or ""),
        "auto_start": 1 if str(form.get("auto_start", 0)) in ("1", "true", "True", "yes") else 0,
        "memory": as_int("memory"),
        "file_size": as_int("file_size", 1048576),
        "file_num": as_int("file_num", 1),
        "cpushares": as_int("cpushares"),
        "enabled": "yes" if str(form.get("enabled", "yes")) in ("1", "yes", "true", "True") else "no",
    }


def container_create(ik, form):
    payload = build_create_payload(form)
    if find_container(ik, payload["name"]):
        raise OpError("容器 %s 已经存在" % payload["name"])
    ik.call("docker_container", "add", payload)
    if payload.get("enabled") == "no":
        # 用户明确不启用：建出来存在即成功，不能等 running 等满超时再报错
        hit, _err = _poll_readback(
            lambda: find_container(ik, payload["name"]),
            CREATE_READBACK_TIMEOUT)
        if hit:
            return payload
        raise OpError("容器 %s 创建已下发（未启用），但回读时不存在（gone，"
                      "未能确认创建成功）。下一步：刷新列表确认后重新创建。"
                      % payload["name"])
    ok, st = wait_state(ik, payload["name"], "running", timeout=STATE_TIMEOUT)
    if ok:
        return payload
    # 中-13：超时不等于没建。回读一次按实际状态如实报，并给下一步——
    # 旧文案一律「已创建但没运行」，容器其实消失时用户重试只会撞
    # 「已经存在」/找不到，越弄越糊涂。
    live = find_container(ik, payload["name"])
    if live is None:
        raise OpError(
            "容器 %s 创建已下发，但回读时已消失（gone，未能确认创建成功）。"
            "下一步：刷新容器列表确认它不在，再查镜像是否存在、固定 IP/端口"
            "是否冲突，处理后重新创建。" % payload["name"])
    state = str(live.get("state") or st or "unknown")
    if state == "running":            # 回读这一拍刚起来
        return payload
    if state == "created":
        raise OpError(
            "容器 %s 已创建但卡在 created（未运行）。"
            "下一步：确认镜像已下载完成、固定 IP 未被占用、端口未冲突，"
            "处理后尝试启动它；不要重复创建同名容器（会报已存在）。"
            % payload["name"])
    raise OpError(
        "容器 %s 已创建但未运行（当前状态 %s）。"
        "下一步：查看容器日志确认退出原因，处理后尝试启动；"
        "不要重复创建同名容器（会报已存在）。" % (payload["name"], state))


# --------------------------------------------------------------------
# 镜像
# --------------------------------------------------------------------
def image_search(ik, keyword, page=1, size=24):
    """在线搜镜像（爱快自家的镜像库索引）。"""
    res = ik.call("docker_image", "show",
                  {"TYPE": "image", "page": int(page), "page_size": int(size),
                   "keyword": str(keyword or "")})
    data = (res.get("results") or {}).get("image") or {}
    return {"total": data.get("total") or 0,
            "page": data.get("page") or page,
            "page_size": data.get("page_size") or size,
            "list": data.get("list") or []}


def _exact_image_any(ik, repo, tag):
    """exact_image 的 library/ 归一版：``nginx`` 与 ``library/nginx``
    在爱快本地记录里可能以任一形态出现，两种都查，避免 already-exists
    回读时把真存在的记录误报成「记录异常」。"""
    img = A.exact_image(ik, repo, tag)
    if img:
        return img
    if "/" not in repo:
        return A.exact_image(ik, "library/" + repo, tag)
    if repo.startswith("library/"):
        return A.exact_image(ik, repo[len("library/"):], tag)
    return None


def image_pull(ik, repo, tag="latest", wait_seconds=20, registries=None,
               ctx=None, timeout=20):
    """下发拉取任务。``wait_seconds`` 内落地就返回 done，否则返回 queued。

    爱快的下载是后台任务，可能几分钟；这里不做长阻塞，前端刷新列表即可看到。

    中-13 tag 预检：调用方传了 ``registries``（加速源列表）时，下发前
    先问上游有没有这个 tag——爱快对不存在的 tag 不报错、只会排队假死。
    全源 404（``no``）直接拒绝且不下发；``unknown``（源连不上/带
    registry host 判不了）照常下发，不误拦。没传 registries 时保持
    旧行为（docker_ops 拿不到 cfg，预检所需的源由 server 传入：
    ``registries=A.resolve_registries(ik, CFG)``）。
    """
    repo = str(repo or "").strip()
    tag = str(tag or "latest").strip() or "latest"
    if not repo:
        raise OpError("镜像不能为空")
    if "@" in repo:
        raise OpError("镜像 %s 是 digest 固定形式，不能按 tag 拉取；"
                      "请填仓库名 + tag" % repo)
    if registries:
        state, detail = A.remote_tag_exists(registries, repo, tag, ctx, timeout)
        if state == "no":
            raise OpError("上游不存在 %s:%s（加速源 %s 均返回 404），未下发拉取"
                          "——请核对仓库名与 tag 是否拼错"
                          % (repo, tag, detail or ""))
        # yes / unknown 都照常下发（unknown 绝不误拦，见 AGENTS）
    ns, _, name = repo.rpartition("/")
    ns = ns or "library"
    since = int(time.time())
    try:
        ik.call("docker_image", "install",
                {"name": name, "tag": tag, "namespace": ns, "image_logo": ""})
    except A.IKuaiError as e:
        if A.is_already_exists(e):
            # 中-13：爱快说「已存在」也要回读核内容——exact_image 查到
            # 且 tag 匹配才报 exists；查不到是记录异常，明说，不假报。
            img = _exact_image_any(ik, repo, tag)
            if img and A.tag_matches(img.get("tag"), tag):
                return {"state": "exists",
                        "message": "本地已有 %s:%s（回读确认，%.1f MB）"
                                   % (repo, tag, (img.get("size") or 0) / 1048576.0)}
            raise OpError(
                "爱快说 %s:%s 已存在相同内容，但回读本地镜像列表没有这条"
                "记录（记录异常），不能确认本地已有。下一步：到爱快本地镜像"
                "页确认/刷新后重试。" % (repo, tag))
        raise

    deadline = time.time() + max(0, int(wait_seconds))
    while time.time() < deadline:
        img = _exact_image_any(ik, repo, tag)
        if img and (img.get("install") or 0) >= since:
            return {"state": "done",
                    "message": "已下载完成（%.1f MB）" % ((img.get("size") or 0) / 1048576.0)}
        time.sleep(2)
    return {"state": "queued", "message": "下载已提交，稍后刷新镜像列表查看进度"}


def image_delete(ik, repo, tag):
    """删镜像。已被容器占用的记录一律拒绝（A.del_local_image 里有安全阀）。"""
    return A.del_local_image(ik, repo, tag)


# --------------------------------------------------------------------
# 网络
# --------------------------------------------------------------------
def networks(ik):
    res = ik.call("docker_network", "show", {"TYPE": "data"})
    return (res.get("results") or {}).get("data") or []


def network_add(ik, form, timeout=CREATE_READBACK_TIMEOUT):
    name = str(form.get("name") or "").strip()
    if not name:
        raise OpError("网络名不能为空")
    subnet = str(form.get("subnet") or "").strip()
    payload = {
        "name": name,
        "subnet": subnet,
        "gateway": str(form.get("gateway") or "").strip(),
        "subnet6": str(form.get("subnet6") or "").strip(),
        "gateway6": str(form.get("gateway6") or "").strip(),
        "comment": encode_field(form.get("comment") or ""),
    }
    ik.call("docker_network", "add", payload)
    # 中-13：异步落地，数秒内多次回读，别只看一眼就报失败
    def _find():
        for n in networks(ik):
            if n.get("name") == name:
                return n
        return None
    hit, err = _poll_readback(_find, timeout)
    if hit:
        return hit
    raise OpError("爱快回了成功，但回读 %.0f 秒网络列表里仍没有 %s%s"
                  " —— 已下发但未能确认，请到爱快后台确认"
                  % (timeout, name, ("（回读异常：%s）" % err) if err else ""))


def network_delete(ik, nid):
    before = {n.get("id") for n in networks(ik)}
    ik.call("docker_network", "del", {"id": nid})
    after = {n.get("id") for n in networks(ik)}
    return nid not in after


# --------------------------------------------------------------------
# Compose
# --------------------------------------------------------------------
def compose_list(ik):
    res = ik.call("docker_compose", "show", {"TYPE": "data"})
    return (res.get("results") or {}).get("data") or []


def compose_details(ik, cid):
    res = ik.call("docker_compose", "show", {"TYPE": "details", "id": cid})
    return res.get("results") or {}


def compose_logs(ik, cid, minutes=30):
    now = int(time.time())
    res = ik.call("docker_compose", "show",
                  {"TYPE": "log", "id": cid,
                   "starttime": now - int(minutes) * 60, "stoptime": now})
    return ((res.get("results") or {}).get("log") or [])


_RUNNING_WORDS = ("running", "up", "started", "start", "yes", "true", "1",
                  "online", "active", "on")
_STOPPED_WORDS = ("stopped", "stop", "down", "exited", "exit", "created",
                  "no", "false", "0", "offline", "inactive", "off", "paused")


def _state_kind(value):
    """把爱快五花八门的状态值归一成 running / stopped / unknown。"""
    if isinstance(value, bool):
        return "running" if value else "stopped"
    text = str(value if value is not None else "").strip().lower()
    if text in _RUNNING_WORDS:
        return "running"
    if text in _STOPPED_WORDS:
        return "stopped"
    # Docker 风格状态文案："Up 3 days" / "Exited (0) 2 hours ago"
    if re.match(r"(up|running)\b", text):
        return "running"
    if re.match(r"(exited|stopped|down|created|paused|dead)\b", text):
        return "stopped"
    return "unknown"


def _item_state(item, fields=("status", "state", "docker_status", "running")):
    """从一条记录里读状态，返回 ``(kind, 原始值说明)``。

    爱快 compose/service 的状态字段名没有公开文档（status/state/
    docker_status 都可能；service 的 data 还带 enabled，调用方把
    enabled 加进 fields——compose 的 enabled 只是「项目启用」，
    不等于在运行，所以默认不认它），所以逐个字段找：找到可识别的就
    用；字段在但值认不出返回 unknown；一个状态字段都没有返回
    ``(None, "")``——调用方必须把这两种都当「未能确认」，不能假报。
    compose 详情里若只有 containers 列表，按成员状态推：全 running
    才算 running，一个都不 running 算 stopped。
    """
    if not isinstance(item, dict):
        return None, ""
    seen = []
    for field in fields:
        if field in item and item.get(field) not in (None, ""):
            kind = _state_kind(item.get(field))
            seen.append("%s=%s" % (field, item.get(field)))
            if kind != "unknown":
                return kind, ", ".join(seen)
    if seen:
        return "unknown", ", ".join(seen)
    members = item.get("containers")
    if isinstance(members, list) and members and all(
            isinstance(m, dict) for m in members):
        kinds = [_item_state(m)[0] for m in members]
        if all(k == "running" for k in kinds):
            return "running", "containers 全 running"
        if kinds and all(k in ("stopped", None, "unknown") for k in kinds) \
                and any(k == "stopped" for k in kinds):
            return "stopped", "containers 无 running"
        return "unknown", "containers 状态混合"
    return None, ""


def _compose_details_item(ik, cid):
    """从 details 接口取项目记录，形态不符/失败返回 None。"""
    try:
        details = compose_details(ik, cid)
    except Exception:                                        # noqa: BLE001
        return None
    # details 形态未公开：results 本身 / results.data（dict 或 list）都认，
    # 但必须 id 对得上或带项目名，避免把空壳/别的项目认成目标。
    cands = [details]
    if isinstance(details, dict):
        data = details.get("data")
        cands.extend(data if isinstance(data, list) else [data])
    for cand in cands:
        if isinstance(cand, dict) and cand and (
                str(cand.get("id")) == str(cid)
                or cand.get("tagname") or cand.get("name")):
            return cand
    return None


def _find_compose(ik, cid):
    """按 id 在编排列表里找项目；列表没有再试 details。找不到返回 None。"""
    for it in compose_list(ik):
        if isinstance(it, dict) and str(it.get("id")) == str(cid):
            return it
    return _compose_details_item(ik, cid)


def compose_action(ik, cid, action, timeout=READBACK_TIMEOUT):
    """编排 up/down/restart/clean，写后回读确认（中-13）。

    爱快字段不确定，所以保守判定：回读项目仍存在且状态字段（若有）
    与期望一致才报成功；状态字段缺失/认不出/仍是旧状态，等满轮询
    窗口后如实返回 ``ok=False``「已下发但未能确认」，不假报。
    restart 是爱快单动作，只能回读到 running 确认（无法区分新旧
    running，这点与容器 restart 的 down→up 两段确认不同）。
    clean 的期望是项目消失或已停止。
    """
    if action not in COMPOSE_ACTIONS:
        raise OpError("不支持的编排操作：%s" % action)
    if _find_compose(ik, cid) is None:
        raise OpError("找不到编排项目 %s" % cid)
    ik.call("docker_compose", action, {"id": cid})
    want = "running" if action in ("up", "restart") else "stopped"
    last = {}

    def _check():
        item = _find_compose(ik, cid)
        if item is None:
            last.update(kind="gone", raw="")
            return ("gone", "") if action == "clean" else None
        kind, raw = _item_state(item)
        if kind in (None, "unknown"):
            # 列表项没状态字段时 details 可能有（或带 containers 成员状态）
            det = _compose_details_item(ik, cid)
            if det is not None:
                dkind, draw = _item_state(det)
                if dkind not in (None, "unknown"):
                    kind, raw = dkind, draw
        last.update(kind=kind, raw=raw)
        return (kind, raw) if kind == want else None

    hit, err = _poll_readback(_check, timeout)
    if hit:
        return True, {"up": "已启动（回读确认）", "down": "已停止（回读确认）",
                      "restart": "已重启（回读确认）",
                      "clean": "已清理（回读确认）"}[action]
    if last.get("kind") == "gone":
        why = "回读时项目已消失（gone）"
    elif last.get("kind") is None:
        why = "回读项目仍在，但未提供可核对的状态字段"
    elif last.get("kind") == "unknown":
        why = "回读项目仍在，但状态字段认不出（%s）" % (last.get("raw") or "?")
    else:
        why = "回读项目仍在，状态仍是 %s（%s）" % (
            last.get("kind"), last.get("raw") or "?")
    return False, ("已下发 %s，但未能确认生效：%s%s——请到爱快后台确认"
                   % (action, why,
                      ("（回读异常：%s）" % err) if err else ""))


def compose_create(ik, form, timeout=CREATE_READBACK_TIMEOUT):
    """新建编排项目。

    ⚠️ 爱快这个接口的完整字段没有官方文档，实测空参数时报缺 ``tagname``。
    这里按「项目名 + compose 内容」提交，失败时把爱快原话抛给用户。
    """
    name = str(form.get("tagname") or form.get("name") or "").strip()
    content = form.get("content") or ""
    if not name:
        raise OpError("项目名不能为空")
    if not str(content).strip():
        raise OpError("compose 内容不能为空")
    payload = {"tagname": name, "content": content}
    ik.call("docker_compose", "add", payload)
    # 中-13：异步落地，数秒内多次回读，别只看一眼就报失败
    def _find():
        for it in compose_list(ik):
            if isinstance(it, dict) and (
                    it.get("tagname") == name or it.get("name") == name):
                return it
        return None
    hit, err = _poll_readback(_find, timeout)
    if hit:
        return hit
    raise OpError("爱快回了成功，但回读 %.0f 秒编排列表里仍没有 %s%s"
                  " —— 已下发但未能确认，该接口字段未完全公开，"
                  "请到爱快后台确认是否需要补充其它参数"
                  % (timeout, name, ("（回读异常：%s）" % err) if err else ""))


# --------------------------------------------------------------------
# 服务设置
# --------------------------------------------------------------------
def server_disks(ik):
    res = ik.call("docker_server", "show", {"TYPE": "disks"})
    return (res.get("results") or {}).get("disks") or []


def save_mirrors(ik, mirrors, current=None):
    """只改镜像加速源，其余字段原样回填（爱快的 save 是全量覆盖）。"""
    cur = dict(current or {})
    if not cur:
        rows = (ik.call("docker_server", "show", {"TYPE": "data"}).get("results") or {}).get("data") or []
        cur = rows[0] if rows else {}
    payload = {
        "mirrors": ",".join([str(m).strip().rstrip("/") for m in (mirrors or []) if str(m).strip()]),
        "workdisk": cur.get("workdisk") or "docker",
        "autostart": cur.get("autostart", 1),
        "enabled": cur.get("enabled") or "yes",
        "comment": cur.get("comment") or "",
    }
    ik.call("docker_server", "save", payload)
    return A.get_mirrors(ik)


def _server_row(ik):
    rows = (ik.call("docker_server", "show", {"TYPE": "data"})
            .get("results") or {}).get("data") or []
    return rows[0] if rows and isinstance(rows[0], dict) else {}


def service_action(ik, action, timeout=SERVICE_READBACK_TIMEOUT):
    """启停爱快自身的 Docker 服务（会连带停/起所有容器，危险）。

    中-13 写后回读：轮询 docker_server data 的 enabled/状态字段，
    与期望一致才报成功；字段缺失/认不出/仍是旧值时等满窗口如实
    返回 ``ok=False``「已下发但未能确认」，不假报。
    """
    if action not in ("up", "down"):
        raise OpError("不支持的服务操作：%s" % action)
    ik.call("docker_server", action, {})
    want = "running" if action == "up" else "stopped"
    last = {}

    def _check():
        row = _server_row(ik)
        # enabled 与 status 若同时存在且互相矛盾（启停中途常见），
        # 不算确认，继续等它们一致。
        kinds = {}
        for field in ("status", "state", "docker_status", "enabled", "running"):
            if field in row and row.get(field) not in (None, ""):
                kind = _state_kind(row.get(field))
                if kind != "unknown":
                    kinds[field] = kind
        kind, raw = _item_state(
            row, fields=("status", "state", "docker_status", "enabled", "running"))
        last.update(kind=kind, raw=raw)
        if kinds and len(set(kinds.values())) > 1:
            last.update(kind="unknown",
                        raw=", ".join("%s=%s" % (k, row.get(k)) for k in kinds))
            return None
        return (kind, raw) if kind == want else None

    hit, err = _poll_readback(_check, timeout)
    if hit:
        return True, ("已启动（回读确认）" if action == "up"
                      else "已停止（回读确认，所有容器会一起停）")
    if last.get("kind") is None:
        why = "回读 docker_server data 未提供可核对的 enabled/状态字段"
    elif last.get("kind") == "unknown":
        why = "回读状态字段认不出或互相矛盾（%s）" % (last.get("raw") or "?")
    else:
        why = "回读状态仍是 %s（%s）" % (last.get("kind"), last.get("raw") or "?")
    return False, ("已下发%s，但未能确认生效：%s%s——请到爱快后台确认"
                   % ("启动" if action == "up" else "停止", why,
                      ("（回读异常：%s）" % err) if err else ""))
