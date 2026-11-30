"""面板：把「界面上的一块」变成一段 JSON。

八种块覆盖了原项目 1242 行界面里的全部结构：
    checks   状态灯列表（环境自检）
    list     通用行列表（权重、依赖更新、任何清单）
    form     输入 + 提交（设置、任务参数、文件选择）
    progress 两条进度 + 日志
    results  结果卡片
    notice   醒目提示（首次使用、错误横幅）
    html     逃生口，给需要自绘的东西（比如钢琴卷帘）
    console  终端：一行可编辑的命令 + 原样回来的输出

面板只负责「长什么样」，不负责「怎么变」。数据变了由业务代码调 set_* 再 bump。
"""

from __future__ import annotations

import threading
import time
from collections import deque


class Panel:
    type = "html"

    def __init__(self, studio, pid: str, title: str = "", col: str = "main",
                 note: str = "", hint: str = "", visible: bool = True,
                 page: str = "") -> None:
        self.studio = studio
        self.id = pid
        self.title = title
        self.col = col
        self.note = note
        self.hint = hint
        self.visible = visible
        # 所属页签（页签由 Studio.pages 定义）。空 = 归第一页；"*" = 每页都显示。
        self.page = page
        self.data: dict = {}
        # 「把字段值推给前端」的计数器：表单字段的 value 不计入指纹（否则用户正在输入的字
        # 会被下一次轮询冲掉），所以宿主改值必须显式声明一次，前端才回填。
        self.apply = 0
        # 折叠：collapse=False 时前端连箭头都不画。collapsed 只是「没记忆时的默认值」，
        # 用户点过之后以浏览器里记的为准（不然每次结构变化都会弹回去）。
        self.collapse = False
        self.collapsed = False
        self.summary = ""

    # 业务代码改完数据调这个，前端下一轮就拿到新内容
    def bump(self) -> None:
        self.studio.view.bump()

    def collapsible(self, collapsed: bool = False, summary: str = "") -> "Panel":
        """允许折叠。放不下的侧栏用它换空间：低频面板收成一行，点开才展开。

        collapsed 只生效于「本地还没存过选择」的情况；有异常时前端会自己展开。
        summary 是折叠后那一行右侧的灰色小字，不传则由前端从字段值里凑。
        """
        self.collapse = True
        self.collapsed = bool(collapsed)
        self.summary = summary
        self.bump()
        return self

    def set(self, **kw) -> None:
        self.data.update(kw)
        self.bump()

    def build(self) -> dict | None:
        if not self.visible:
            return None
        d: dict = {"id": self.id, "type": self.type, "col": self.col}
        if self.title:
            d["title"] = self.title
        if self.note:
            d["note"] = self.note
        if self.hint:
            d["hint"] = self.hint
        if self.page:
            d["page"] = self.page
        d.update(self.data)
        if self.apply:
            d["apply"] = self.apply
        if self.collapse:
            d["collapse"] = True
            d["collapsed"] = self.collapsed
            if self.summary:
                d["summary"] = self.summary
        return d


class HtmlPanel(Panel):
    type = "html"

    def __init__(self, studio, pid, html: str = "", card: bool = True, **kw) -> None:
        super().__init__(studio, pid, **kw)
        self.data = {"html": html, "card": card}

    def set_html(self, html: str) -> None:
        self.set(html=html)


class NoticePanel(Panel):
    type = "notice"

    def __init__(self, studio, pid, title: str = "", text: str = "", tone: str = "accent",
                 icon: str = "bi-info-circle", actions: list | None = None, visible: bool = False, **kw) -> None:
        super().__init__(studio, pid, visible=visible, **kw)
        self.data = {"title": title, "text": text, "tone": tone, "icon": icon,
                     "actions": actions or []}

    def show(self, title: str, text: str = "", tone: str | None = None,
             actions: list | None = None) -> None:
        self.visible = True
        if tone:
            self.data["tone"] = tone
        self.data["title"] = title
        self.data["text"] = text
        if actions is not None:
            self.data["actions"] = actions
        self.bump()

    def hide(self) -> None:
        if self.visible:
            self.visible = False
            self.bump()


class FormPanel(Panel):
    type = "form"

    def __init__(self, studio, pid, fields: list | None = None, submit: dict | None = None,
                 buttons: list | None = None, **kw) -> None:
        super().__init__(studio, pid, **kw)
        self.data = {"fields": fields or []}
        if submit:
            self.data["submit"] = submit
        if buttons:
            self.data["buttons"] = buttons

    def set_fields(self, fields: list) -> None:
        self.set(fields=fields)

    def set_values(self, **kw) -> None:
        """改字段当前值，并让前端回填一次。

        用在场合成之后：套用预设、恢复默认值、按上一张图的参数回填。
        `apply` 递增是必需的——指纹里不含 value（见 Panel.apply 的注释）。
        """
        for f in self.data.get("fields", []):
            key = f.get("key")
            if key in kw:
                f["value"] = kw[key]
        self.apply += 1
        self.bump()

    def set_submit(self, submit: dict | None) -> None:
        self.set(submit=submit)

    def set_buttons(self, buttons: list) -> None:
        self.set(buttons=buttons)


class ListPanel(Panel):
    type = "list"

    def __init__(self, studio, pid, items: list | None = None, actions: list | None = None,
                 empty: str = "", **kw) -> None:
        super().__init__(studio, pid, **kw)
        self.data = {"items": items or [], "empty": empty}
        if actions:
            self.data["actions"] = actions

    def set_items(self, items: list, note: str | None = None) -> None:
        if note is not None:
            self.note = note
        self.set(items=items)


class ChecksPanel(ListPanel):
    """状态灯列表。跟 list 的区别是前端按 status 画点，且固定三档语义。"""
    type = "checks"

    def __init__(self, studio, pid, items: list | None = None, actions: list | None = None, **kw) -> None:
        super().__init__(studio, pid, items, actions, **kw)
        self.data["empty"] = "尚未检测"


class ResultsPanel(Panel):
    type = "results"

    MAX = 60

    def __init__(self, studio, pid, empty: str = "尚无结果", **kw) -> None:
        super().__init__(studio, pid, **kw)
        self.data = {"items": [], "empty": empty}

    def add(self, item: dict) -> None:
        items = list(self.data["items"])
        items.append(item)
        if len(items) > self.MAX:
            items = items[-self.MAX:]
        self.data["items"] = items
        self.bump()

    def clear(self) -> None:
        self.data["items"] = []
        self.bump()

    def count(self) -> int:
        return len(self.data["items"])


class ProgressPanel(Panel):
    """进度条读的是任务中心的当前状态，业务代码不需要自己维护。

    之所以不把进度塞进面板数据：任务可能被刷新页面、被另一个标签页接管，
    只有任务中心知道真相。面板只当观察者。
    """
    type = "progress"

    def __init__(self, studio, pid, overall_label: str = "总进度",
                 current_label: str = "当前任务", **kw) -> None:
        super().__init__(studio, pid, **kw)
        self.overall_label = overall_label
        self.current_label = current_label

    def build(self) -> dict | None:
        d = super().build()
        if d is None:
            return None
        j = self.studio.jobs.display()
        d.update({
            "status": j.get("label") or "就绪",
            "attach": j.get("attach") or "",
            "overall": j.get("overall") or 0.0,
            "overall_text": j.get("overall_text") or "",
            "current": j.get("current") or 0.0,
            "current_text": j.get("current_text") or "",
            "overall_label": self.overall_label,
            "current_label": self.current_label,
            "stats": j.get("stats") or [],
        })
        return d


class ConsolePanel(Panel):
    """终端：一行可编辑的命令 + 原样回来的输出。

    和 progress 里的日志不是一回事：日志是「任务在说话」，终端是「你在跟程序说话」。
    给「最终靠一条命令驱动底层工具」的项目用——表单把参数拼成命令填进来，
    用户在跑之前还能改，输出逐行回到同一个框里。这类工具的原貌本来就是
    `ffmpeg -i a.wav -c:a aac b.m4a`，把这条命令藏进表单反而看不到发生了什么。

    输出走独立游标（道理同日志）：跑 `pip install` 刷几千行，页面不会因此重发整棵面板树。

    默认执行器是「拆词 → 子进程 → 逐行回显 → 退出码」，所以 `st.console()` 什么都不配
    就能用。要拦截命令（例如把 `train --lr 0.1` 解析成自己的函数调用），给它一个
    runner 函数即可，签名 `(command, emit, cancel) -> bool | None`。
    """

    type = "console"
    CAP = 1500

    def __init__(self, studio, pid: str = "console", title: str = "终端",
                 col: str = "full", prompt: str = ">", cwd=None,
                 placeholder: str = "输入命令，回车执行", hint: str = "",
                 page: str = "") -> None:
        super().__init__(studio, pid, title=title, col=col, hint=hint, page=page)
        self._lines: deque = deque(maxlen=self.CAP)
        self._seq = 0
        self._lock = threading.RLock()
        self.runner = None
        self.data = {
            "prompt": prompt,
            "value": "",
            "cwd": str(cwd or studio.paths.root),
            "placeholder": placeholder,
        }

    # ---------- 输出 ----------
    def push(self, text: str, tone: str = "") -> None:
        """追加一行。不 bump：走独立游标，前端只拉新增的行。"""
        with self._lock:
            self._seq += 1
            self._lines.append({
                "seq": self._seq,
                "time": time.strftime("%H:%M:%S"),
                "text": str(text),
                "tone": tone,
            })

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()

    def since(self, seq: int) -> dict:
        with self._lock:
            lines = [e for e in self._lines if e["seq"] > seq]
            # 游标比服务端还大 = 服务重启过或刚清空，让前端丢掉本地那堆行
            return {"seq": self._seq, "lines": lines, "reset": seq > self._seq}

    # ---------- 命令行 ----------
    def set_command(self, command: str) -> None:
        """把命令填进输入行（用户在跑之前还能改）。"""
        self.data["value"] = str(command)
        self.apply += 1
        self.bump()

    def set_cwd(self, cwd) -> None:
        self.data["cwd"] = str(cwd)
        self.apply += 1
        self.bump()

    def on_run(self, fn):
        """替换默认执行器。fn(command, emit, cancel) -> bool | None。"""
        self.runner = fn
        return fn

    def execute(self, command: str, emit, cancel=None) -> bool:
        """执行一条命令。在任务线程里被调用，所以这里可以放心阻塞。"""
        from pathlib import Path

        from .proc import split_cmd

        command = str(command or "").strip()
        if not command:
            return False
        self.push(f"{self.data['prompt']} {command}", "cmd")
        self.data["value"] = ""
        self.apply += 1
        self.bump()

        fn = self.runner
        if fn is not None:
            return bool(fn(command, emit, cancel))

        argv = split_cmd(command)
        if not argv:
            emit("console", {"text": "命令为空", "tone": "err"})
            return False
        raw_cwd = self.data.get("cwd") or None
        cwd = Path(raw_cwd) if raw_cwd else None
        code = self.studio.proc.stream(
            argv, emit, cancel, cwd=cwd,
            on_line=lambda line: emit("console", line),
        )
        if code == 127:
            emit("console", {"text": f"找不到命令：{argv[0]}", "tone": "err"})
        elif code == 126:
            emit("console", {"text": f"无法启动：{argv[0]}", "tone": "err"})
        ok = code == 0
        emit("console", {"text": f"[退出码 {code}]", "tone": "ok" if ok else "err"})
        return ok

    def build(self) -> dict | None:
        d = super().build()
        if d is None:
            return None
        d["seq"] = self._seq
        return d
