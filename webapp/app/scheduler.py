#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定时调度器。

一个后台线程，每 15 秒醒一次，检查有没有到点的定时任务：

  · 到点后**先推进 next_run 再执行**，这样即使任务执行很久、或者调度线程
    卡住，也不会重复触发同一个任务（补跑风暴）。
  · 如果此刻已有更新任务在跑，本次直接记一条「跳过」，不会排队堆积。
  · 任务跑完由 JobManager 回调 ``on_job_finish``，把结果写回任务记录。

为什么不用 cron 表达式：用户只需要「每隔几小时」和「每天几点」两种，
两个字段就够了；手写 cron 解析反而容易在时区/夏令时上出错。
"""

import sys
import threading
import time

import jobs as J
import store as S


class Scheduler(threading.Thread):
    TICK_SECONDS = 15
    START_DELAY = 4              # 等服务端口起来再开始，避免启动日志互相干扰

    def __init__(self, store, manager):
        super(Scheduler, self).__init__(daemon=True, name="ikuai-scheduler")
        self.store = store
        self.manager = manager
        self._stop = threading.Event()
        self.last_tick = 0.0
        self.triggered = 0

    # -- 生命周期 --------------------------------------------------
    def stop(self):
        self._stop.set()

    def run(self):
        self._stop.wait(self.START_DELAY)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:                      # noqa: BLE001
                # 调度线程绝不能因为单次异常整个退出
                self._say("[调度] 异常 %s: %s" % (type(e).__name__, e))
            self._stop.wait(self.TICK_SECONDS)

    @staticmethod
    def _say(msg):
        try:
            sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
            sys.stdout.flush()
        except Exception:
            pass

    # -- 一轮检查 --------------------------------------------------
    def tick(self):
        now = time.time()
        self.last_tick = now
        for item in self.store.schedules():
            # 单 item 隔离（中-18）：一条任务数据坏了/抛错，只记它自己，
            # 不能中断后续全部、更不能每 15 秒在同一处重复失败饿死后面。
            try:
                if not item.get("enabled"):
                    continue
                nxt = float(item.get("next_run") or 0)
                if not nxt:
                    # 老数据或手动改过文件：补一个排期，不立刻触发
                    self.store.set_next_run(item["id"],
                                            S.next_run_after(item, now))
                    continue
                if now < nxt:
                    continue
                self._fire(item, now)
            except Exception as e:                      # noqa: BLE001
                self._say("[调度] %s 本轮异常（已隔离，不影响其他任务）：%s: %s"
                          % (item.get("name") or item.get("id"),
                             type(e).__name__, e))
                try:
                    self.store.mark_result(item["id"], "fail",
                                           "调度异常：%s" % e)
                except Exception:                       # noqa: BLE001
                    pass

    @staticmethod
    def _retry_after(item, now):
        """忙碌跳过后的重试时刻：不吞整轮。间隔任务最多等 5 分钟
        （且不超过自身周期），每天任务 15 分钟后重试。"""
        try:
            every = int(item.get("every") or 0)
        except (TypeError, ValueError):
            every = 0
        if every > 0:
            return now + min(300, every * 60)
        return now + 900

    def _fire(self, item, now):
        sid = item["id"]
        # 先把排期推到下一个点，保证「无论后面发生什么都只触发一次」
        self.store.set_next_run(sid, S.next_run_after(item, now))

        if item["mode"] == "update" and not item["targets"]:
            self.store.mark_result(sid, "skip", "未选择目标容器，已跳过")
            return

        # 不再先 is_busy 再 create（中-18：两步非原子，手动任务插进来时
        # 会把「忙」记成 fail）。直接 create，BusyError 就是 skip。
        try:
            job = self.manager.create(
                item["mode"],
                item["targets"],
                item.get("tag") or None,
                auto=True,
                schedule_id=sid,
                # 定时「只检测」是自动检测，套豁免名单；自动更新的显式目标不受影响
                check_exclude=(self.store.check_exclude()
                               if item["mode"] == "check" else None),
            )
        except J.BusyError as e:
            # 忙不是失败：记 skip，并把排期改到几分钟后重试 —— 长更新
            # 不该把整轮（甚至多轮）检测吞掉。
            retry = self._retry_after(item, now)
            self.store.set_next_run(sid, retry)
            self.store.mark_result(
                sid, "skip", "%s（%s 后重试）"
                % (e, time.strftime("%H:%M", time.localtime(retry))))
            self._say("[调度] %s 跳过：%s" % (item["name"], e))
            return
        except Exception as e:                          # noqa: BLE001
            self.store.mark_result(sid, "fail", str(e))
            self._say("[调度] %s 启动失败：%s" % (item["name"], e))
            return

        # mark_run 与任务快速结束的回写竞态由 store.mark_run 的守卫处理：
        # 同一 job 已回写 ok/fail 时不再覆盖成 running。
        self.store.mark_run(sid, job.id)
        self.triggered += 1
        self._say("[调度] 触发「%s」→ %s（任务 %s）"
                  % (item["name"], S.describe_frequency(item), job.id))

    # -- 任务结束回调（由 JobManager 调用）---------------------------
    def on_job_finish(self, job):
        # 与 add_schedule_id 同锁取快照：check 复用时后加入的调度 id
        # 也能拿到回写，不会永不回写。
        snap = getattr(job, "schedule_ids_snapshot", None)
        sids = snap() if callable(snap) else list(
            getattr(job, "schedule_ids", []) or [])
        if not sids:
            sid = getattr(job, "schedule_id", "")
            sids = [sid] if sid else []
        if not sids:
            return
        status = "ok" if job.ok else "fail"
        message = job.final_message or ("已完成" if job.ok else "执行失败")
        for sid in sids:
            self.store.mark_result(sid, status, message, job_id=job.id)
