"""视图：宿主侧的唯一真相。

浏览器不持有状态，它每 0.3–1.2 秒问一次「有没有新东西」：
  - rev 变了 → 带回完整 view（只有面板内容真的变了才会变）
  - 日志游标变了 → 只回新增的行
  - 游标比服务端旧 → 带 reset，让页面丢掉本地缓存重建

这么设计的理由很实际：服务重启、页面刷新、开多个标签页，看到的必须是同一份状态。
原项目第二轮把任务从页面搬到后端之后就是这个模型，这里把它扩展到了整个页面。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque


class View:
    LOG_CAP = 1500

    def __init__(self, app: dict | None = None, pages: list | None = None) -> None:
        self.rev = 1
        self.app: dict = app or {}
        # 导航定义：[{"id","label","icon","group","disabled"}]。为空表示单页，界面跟以前一样。
        self.pages: list = list(pages or [])
        # 作业控制条：{"page","start":{"id","label","icon","from"},"hint"}。
        # 停止 / 强制停止由前端直接打 /api/control，只有「开始」需要宿主指定任务。
        self.jobbar: dict = {}
        self._panels: "OrderedDict[str, object]" = OrderedDict()
        self._job: dict = {}
        self._lock = threading.RLock()
        self._log: deque = deque(maxlen=self.LOG_CAP)
        self.log_seq = 0
        self._toasts: list[dict] = []
        # 终端只有一个：一个程序一个终端，和 shell 的直觉一致。多终端可以用 html 面板自绘。
        self.console = None

    # ---------- 变更通知 ----------
    def bump(self) -> None:
        with self._lock:
            self.rev += 1

    def set_app(self, **kw) -> None:
        with self._lock:
            before = dict(self.app)
            self.app.update({k: v for k, v in kw.items() if v is not None})
            if self.app != before:
                self.rev += 1

    def badge(self, key: str, text: str, tone: str = "", icon: str = "", mono: bool = False) -> None:
        """右上角的状态胶囊。key 相同就覆盖，所以可以反复刷而不堆叠。"""
        with self._lock:
            badges = list(self.app.get("badges") or [])
            item = {"key": key, "text": text, "tone": tone, "icon": icon, "mono": mono}
            for i, b in enumerate(badges):
                if b.get("key") == key:
                    if {**b, **item} != b:
                        badges[i] = item
                        self.app["badges"] = badges
                        self.rev += 1
                    return
            badges.append(item)
            self.app["badges"] = badges
            self.rev += 1

    def drop_badge(self, key: str) -> None:
        with self._lock:
            badges = [b for b in (self.app.get("badges") or []) if b.get("key") != key]
            if len(badges) != len(self.app.get("badges") or []):
                self.app["badges"] = badges
                self.rev += 1

    # ---------- 面板 ----------
    def add_panel(self, panel) -> None:
        with self._lock:
            self._panels[panel.id] = panel
            self.rev += 1

    def get_panel(self, pid: str):
        return self._panels.get(pid)

    def panels(self) -> list:
        """面板清单（按加入顺序）。宿主要遍历所有面板时用这个。"""
        with self._lock:
            return list(self._panels.values())

    def drop_panel(self, pid: str) -> None:
        with self._lock:
            if self._panels.pop(pid, None) is not None:
                self.rev += 1

    # ---------- 任务态 ----------
    def set_job(self, data: dict) -> None:
        with self._lock:
            if data != self._job:
                self._job = data
                self.rev += 1

    def job(self) -> dict:
        return dict(self._job)

    # ---------- 日志 ----------
    def log_line(self, text: str, tone: str = "") -> None:
        """只推进日志游标，**不动 rev**。

        日志是独立通道：游标一变前端就 append，不需要重发视图。早先这里顺手 bump 了
        rev，结果是每打一行日志都让浏览器把整棵面板树（几百行台账、几十张结果卡）
        重新收一遍——一个跑 200 张图的任务能白传十几 MB。真正改了面板的代码本来就会
        自己 bump，所以去掉它不丢信息。
        """
        with self._lock:
            self.log_seq += 1
            self._log.append({
                "seq": self.log_seq,
                "time": time.strftime("%H:%M:%S"),
                "text": str(text),
                "tone": tone,
            })

    def log_since(self, seq: int) -> dict:
        with self._lock:
            lines = [e for e in self._log if e["seq"] > seq]
            return {"seq": self.log_seq, "lines": lines}

    # ---------- 终端 ----------
    def add_console(self, panel) -> None:
        with self._lock:
            self.console = panel
            self.rev += 1

    def console_since(self, seq: int) -> dict | None:
        p = self.console
        return None if p is None else p.since(seq)

    # ---------- 浮层提示 ----------
    def toast(self, text: str, tone: str = "info") -> None:
        with self._lock:
            self._toasts.append({"text": str(text), "tone": tone})

    def take_toasts(self) -> list[dict]:
        with self._lock:
            out, self._toasts = self._toasts, []
            return out

    # ---------- 快照 ----------
    def snapshot(self) -> dict:
        with self._lock:
            panels = []
            for p in self._panels.values():
                built = p.build()
                if built:
                    panels.append(built)
            return {"app": self.app, "panels": panels, "job": self._job,
                    "pages": self.pages, "jobbar": self.jobbar}
