"""任务中心：所有耗时活儿都在这里，页面只是观众。

一条硬规矩：同一时刻只跑一个任务。这是本地工具的常识（一台机器一块显卡、一份 .venv），
也省掉了并发写配置、抢日志、抢模型的全部麻烦。

两种停法，对应两种现实：
  - 优雅取消：置标志，在阶段/文件边界退出。能保住已完成的产物。
  - 强制停止：往工作线程注入 BaseException。torch 的一次前向推理打断不了，
    但阶段之间能立刻断，实测 0.06–0.3 秒。

强制停止的异常必须继承 BaseException —— 下游库里有大量 `except Exception`，
用普通异常会被就地吞掉，注入等于没注入。这是原项目踩出来的，注释留在这儿。
"""

from __future__ import annotations

import ctypes
import json
import threading
import time
import traceback
import uuid
from pathlib import Path

from .log import get

log = get("jobs")

STATE_FILE = "job.json"


class Cancelled(Exception):
    """优雅取消。"""


class HardStop(BaseException):
    """强制停止。刻意不继承 Exception（见模块说明）。"""


class Job:
    def __init__(self, jid: str, kind: str, title: str, meta: dict | None = None) -> None:
        self.id = jid
        self.kind = kind
        self.title = title
        self.meta = dict(meta or {})
        self.status = "running"
        self.message = ""
        self.started = time.time()
        self.finished: float | None = None
        self.progress = {"overall": 0.0, "overall_text": "准备中",
                         "current": 0.0, "current_text": "", "stats": []}
        self.results: list = []
        self.cancel = threading.Event()
        self.hard = threading.Event()
        self._lock = threading.RLock()

    def state(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title,
                "status": self.status, "started": self.started,
                "finished": self.finished, "message": self.message,
                "progress": dict(self.progress), "results": len(self.results)}


class Jobs:
    def __init__(self, studio) -> None:
        self.studio = studio
        self._lock = threading.RLock()
        self._current: Job | None = None
        self._last: Job | None = None
        self._worker: threading.Thread | None = None
        self._ident: int | None = None
        self._interrupted: dict | None = None
        self._load_last()

    # ---------- 持久化 ----------
    def _path(self) -> Path:
        return self.studio.paths.state / STATE_FILE

    def _load_last(self) -> None:
        try:
            p = self._path()
            if not p.exists():
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("status") == "running":
                data["status"] = "interrupted"
                data["message"] = "上次退出时任务没跑完，无法从中途恢复"
                self._interrupted = data
                p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                log.warning("上次有任务未完成：%s", data.get("title"))
        except Exception:
            log.debug("读取任务快照失败", exc_info=True)

    def _persist(self, job: Job) -> None:
        try:
            p = self._path()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(job.state(), ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(p)
        except Exception:
            log.debug("写入任务快照失败", exc_info=True)

    @property
    def interrupted(self) -> dict | None:
        return self._interrupted

    def dismiss_interrupted(self) -> None:
        self._interrupted = None

    # ---------- 查询 ----------
    def running(self) -> Job | None:
        with self._lock:
            if self._current is not None and self._current.status == "running":
                return self._current
            return None

    def latest(self) -> Job | None:
        with self._lock:
            return self._current or self._last

    def display(self) -> dict:
        """给进度面板和按钮状态用的摘要。"""
        job = self.latest()
        if job is None:
            if self._interrupted:
                return {"label": "已中断", "running": False, "attach": "",
                        "overall": 0.0, "overall_text": self._interrupted.get("message", ""),
                        "current": 0.0, "current_text": ""}
            return {"label": "就绪", "running": False, "attach": "",
                    "overall": 0.0, "overall_text": "等待任务", "current": 0.0, "current_text": ""}
        labels = {"running": job.title, "done": "完成", "failed": "失败",
                  "cancelled": "已取消", "stopped": "已强制停止", "interrupted": "已中断"}
        p = job.progress
        return {
            "label": labels.get(job.status, job.status),
            "running": job.status == "running",
            "attach": "任务在服务端运行 · 可关闭页面" if job.status == "running" else "",
            "overall": p.get("overall", 0.0), "overall_text": p.get("overall_text", ""),
            "current": p.get("current", 0.0), "current_text": p.get("current_text", ""),
            "stats": p.get("stats") or [],
            "id": job.id, "kind": job.kind, "title": job.title,
        }

    # ---------- 启动 ----------
    def start(self, kind: str, title: str, fn, meta: dict | None = None) -> Job | None:
        with self._lock:
            if self.running() is not None:
                return None
            job = Job(uuid.uuid4().hex[:8], kind, title, meta)
            self._current = job
            self._interrupted = None
        log.info("任务开始 [%s] %s", job.id, title)
        self._sync(job)
        worker = threading.Thread(target=self._run, args=(job, fn), daemon=True,
                                  name=f"job-{kind}-{job.id}")
        self._worker = worker
        worker.start()
        # 线程刚起来就有人按「强制停止」的话，_run 里那行赋值可能还没跑到。
        # 这里先按 Thread.ident 补上，强停不会因为抢跑而失效。
        # 注意别用 self._worker：极快的作业可能已经跑完，_finish 把它清成 None 了。
        if self.running() is not None:
            self._ident = worker.ident
        return job

    def _run(self, job: Job, fn) -> None:
        self._ident = threading.get_ident()
        emit = self._make_emit(job)
        try:
            result = fn(emit, job.cancel)
            if job.status == "running":
                # 强停优先于取消：两个标志都被置上的时候，用户按的是「立即中断」
                if job.hard.is_set():
                    job.status = "stopped"
                elif job.cancel.is_set():
                    job.status = "cancelled"
                elif result is False:
                    job.status = "failed"
                else:
                    job.status = "done"
        except HardStop:
            job.status = "stopped"
            job.message = "已强制停止"
        except Cancelled:
            job.status = "cancelled"
        except (KeyboardInterrupt, SystemExit):
            job.status = "cancelled"
        except BaseException as exc:  # noqa: BLE001
            job.status = "failed"
            job.message = str(exc) or type(exc).__name__
            log.error("任务失败 [%s]：%s", job.id, job.message)
            log.debug("异常回溯", exc_info=True)
            emit("log", f"[异常] {traceback.format_exc(limit=3).strip().splitlines()[-1]}")
        finally:
            job.finished = time.time()
            if job.status == "done":
                with job._lock:
                    # stats 是业务给的统计格（总数/成功/失败/耗时），收尾时不能丢
                    job.progress = {
                        "overall": 1.0,
                        "overall_text": job.progress.get("overall_text") or "完成",
                        "current": 1.0,
                        "current_text": job.progress.get("current_text") or "完成",
                        "stats": job.progress.get("stats") or [],
                    }
            with self._lock:
                self._last = job
                self._current = None
                self._worker = None
                self._ident = None
            self._sync(job)
            self._persist(job)
            log.info("任务结束 [%s] %s · %.1fs", job.id, job.status, job.finished - job.started)
            # 任务收尾后让业务方有机会刷新「环境自检」这类派生数据
            for cb in self.studio._finish_hooks:
                try:
                    cb(job)
                except Exception:
                    log.debug("收尾回调失败", exc_info=True)

    def _sync(self, job: Job | None) -> None:
        if job is None:
            self.studio.view.set_job({})
            return
        # started / finished 也带上：前端的作业控制条要显示「已用多久」，
        # 那是本地按秒算的，起点得由服务端给。
        self.studio.view.set_job({
            "id": job.id, "kind": job.kind, "title": job.title,
            "running": job.status == "running", "status": job.status,
            "started": job.started, "finished": job.finished,
        })

    def _make_emit(self, job: Job):
        view = self.studio.view

        def emit(kind: str, payload=None) -> None:
            try:
                if kind == "log":
                    text = str(payload)
                    tone = ""
                    if text.startswith("[失败]") or text.startswith("[异常]"):
                        tone = "err"
                    elif text.startswith("✓"):
                        tone = "ok"
                    view.log_line(text, tone)
                elif kind == "progress":
                    data = dict(payload or {})
                    with job._lock:
                        job.progress = {
                            "overall": float(data.get("overall", job.progress["overall"]) or 0.0),
                            "overall_text": str(data.get("overall_text") or job.progress["overall_text"]),
                            "current": float(data.get("current", job.progress["current"]) or 0.0),
                            "current_text": str(data.get("current_text") or job.progress["current_text"]),
                            # stats: [{"label","value","tone"}]，整组替换；不传则沿用
                            "stats": data.get("stats") or job.progress.get("stats") or [],
                        }
                        snap = dict(job.progress)
                    view.set_job({"id": job.id, "kind": job.kind, "title": job.title,
                                  "running": job.status == "running", "status": job.status,
                                  "started": job.started, "finished": job.finished})
                    view.bump()
                    _ = snap
                elif kind == "stage":
                    label, frac = payload
                    job.progress["current"] = max(0.0, min(1.0, float(frac)))
                    job.progress["current_text"] = str(label)
                    view.bump()
                elif kind == "result":
                    job.results.append(payload)
                    self.studio.result(payload)
                elif kind == "console":
                    # 终端的输出走独立通道，不碰全局日志——pip 刷几千行时日志不该被淹
                    con = view.console
                    if con is not None:
                        if isinstance(payload, dict):
                            con.push(payload.get("text", ""), payload.get("tone", ""))
                        else:
                            con.push(str(payload))
                elif kind == "file_error":
                    view.log_line(f"文件失败：{payload}", "err")
                else:
                    view.log_line(str(payload))
            except Exception:
                log.debug("推送事件失败", exc_info=True)

        return emit

    # ---------- 停止 ----------
    def cancel(self, hard: bool = False) -> bool:
        job = self.running()
        if job is None:
            return False
        job.cancel.set()
        if hard:
            job.hard.set()
            # 宿主注册的强停回调先跑：它比注入异常更懂自己（宿主可能要顺手卸载半途的模型，
            # 否则下次显存里躺着半个状态）。注册在 Studio.job(hard=...) 上。
            spec = self.studio._jobs.get(job.kind) or {}
            hook = spec.get("hard")
            if callable(hook):
                try:
                    hook()
                except Exception:
                    log.exception("强制停止回调失败")
            self.inject_hard_stop()
            self.studio.proc.kill_all()
            self.studio.view.log_line("[强制停止] 已中断线程并终止外部进程", "err")
        return True

    def inject_hard_stop(self) -> bool:
        """往工作线程挂一个待抛异常，CPython 会在它回到字节码循环时抛出。"""
        worker = self._worker
        ident = self._ident or (worker.ident if worker is not None else None)
        if ident is None or worker is None or not worker.is_alive():
            log.warning("强制停止：没有正在运行的任务线程")
            return False
        try:
            res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(ident), ctypes.py_object(HardStop)
            )
        except Exception:
            log.exception("强制停止：注入失败")
            return False
        if res == 0:
            return False
        if res > 1:
            # 文档要求：命中多个线程必须立刻撤销，否则会误伤
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), None)
            log.error("强制停止：中断命中 %d 个线程，已撤销", res)
            return False
        log.warning("强制停止：已向线程 %s 注入中断", ident)
        return True

    def shutdown(self) -> int:
        job = self.running()
        if job is None:
            return 0
        job.status = "interrupted"
        job.message = "程序退出，任务中断"
        job.cancel.set()
        self.inject_hard_stop()
        self._persist(job)
        log.warning("退出时中断任务 [%s] %s", job.id, job.title)
        return 1
