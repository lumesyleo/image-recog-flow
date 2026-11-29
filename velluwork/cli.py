"""把一条命令行包成「表单 → 任务 → 日志」。

这是整个框架最短的一条路。一个只有 `python xxx.py --in a --level 3` 的工具，
要变成一个能点的界面，本来要写：拆参数、拼引号、起进程、转发输出、判退出码、
接取消、把进度换算成百分比。这些和业务一点关系都没有，所以收在这里。

    spec = cli.Spec(
        'ffmpeg -y -i {src} -vn -c:a {codec} -b:a {bitrate}k {dst}',
        fields=[
            {"key": "src", "label": "源文件", "type": "file"},
            {"key": "codec", "label": "编码", "type": "select",
             "options": [{"value": "aac", "label": "AAC"}, {"value": "libmp3lame", "label": "MP3"}]},
            {"key": "bitrate", "label": "码率", "type": "number", "value": 192},
            {"key": "dst", "label": "输出", "value": "out.m4a"},
        ])

    @st.job("go")
    def go(emit, cancel, params):
        return spec.run(params, emit, cancel, procs=st.proc,
                        on_line=lambda line: {"overall": cli.parse_percent(line)})

三件事值得解释：

**为什么用「先切词、再替换」而不是「先替换、再切词」**。后者要先给值加引号，
再指望分词器把引号解析对；Windows 路径带反斜杠时，`shlex` 会把 `\\模` 当转义吃掉。
先 `split_cmd` 把模板切成 argv，再把每个 token 里的占位符替换掉，空格和反斜杠
天生就在同一个元素里，一个引号都不用写。

**为什么有 `[[ ... ]]`**。命令行工具的开关参数往往是成对的（`-q {q}`），
可选参数留空时不能把 `-q` 一个人留在那儿。块里任何一个占位符为空，整块消失：

    [[-b:a {bitrate}k]]      # bitrate 空 → 这一段整个不出现
    [[--level {level}]]

布尔开关用 `?` 开头，值为真才保留（`true` / `1` / `yes` / `on` / 非零数字都算真）：

    [[?overwrite --yes]]     # 勾上「覆盖」才带这个参数
    [[?loud -v]]

**为什么进度要用 `on_line` 而不是回调 `progress`**。CLI 的进度就在它的输出里，
`45.2%` 或 `3/10`。`on_line` 收到每一行，返回一个 progress dict 就推一次。
默认 0.15 秒节流：ffmpeg 一秒能打十几行，每行都推会把面板树重发十几遍。
"""

from __future__ import annotations

import re
import time

from .log import get
from .proc import Procs, split_cmd

log = get("cli")

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w]*)\}")
_COND = re.compile(r"\[\[(.*?)\]\]", re.S)
_FLAG = re.compile(r"\?\s*([A-Za-z_]\w*)\s*")
_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_RATIO = re.compile(r"(?<![\w.])(\d{1,6})\s*/\s*(\d{1,6})(?![\w.])")

_TRUTHY = {"1", "true", "yes", "on", "y", "t"}


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in _TRUTHY


def parse_percent(line: str) -> float | None:
    """从一行输出里抠出 `45.2%` → 0.452。没有就返回 None。"""
    m = _PCT.search(str(line or ""))
    if not m:
        return None
    try:
        return max(0.0, min(1.0, float(m.group(1)) / 100.0))
    except ValueError:
        return None


def parse_ratio(line: str) -> tuple[int, int] | None:
    """从一行输出里抠出 `3/10` → (3, 10)。`1920/1080` 这种会被分母过滤掉。"""
    m = _RATIO.search(str(line or ""))
    if not m:
        return None
    done, total = int(m.group(1)), int(m.group(2))
    if total <= 0 or done > total:
        return None
    return done, total


class Spec:
    """一条命令 + 它的参数表。

    `fields` 和 `st.form(fields=...)` 是同一份结构，所以同一份声明既画界面，
    又做校验，又填命令。改字段不用改两处——这是它比手写 `emit` 省事的地方。
    """

    def __init__(self, template: str, fields: list | None = None, cwd=None,
                 env: dict | None = None, timeout: float | None = None) -> None:
        self.template = template
        self.fields = list(fields or [])
        self.cwd = cwd
        self.env = dict(env or {})
        self.timeout = timeout

    # ---------------------------------------------------------------- 校验
    def defaults(self) -> dict:
        """字段的初始值，直接喂给 `st.form(fields=...)` 用同一份声明。"""
        return {f["key"]: f["value"] for f in self.fields if "value" in f}

    def missing(self, params: dict) -> list[str]:
        """没填的必填项（`optional: True` 和布尔开关不算）。"""
        out = []
        for f in self.fields:
            if f.get("optional") or f.get("type") == "bool":
                continue
            if not self._text(params, f["key"]):
                out.append(str(f.get("label") or f["key"]))
        return out

    @staticmethod
    def _text(params: dict, key: str) -> str:
        v = (params or {}).get(key)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "1" if v else ""
        return str(v).strip()

    # ---------------------------------------------------------------- 拼命令
    def _block(self, params: dict, inner: str) -> str:
        """`[[...]]` 的去留。`?flag` 开头按布尔判定；其余看块里占位符是否都填了。

        没有占位符、也没有 `?` 的块永远保留——写它本来就没意义，保留比静默吞掉好排查。
        """
        flag = _FLAG.match(inner)
        if flag:
            if not _truthy((params or {}).get(flag.group(1))):
                return ""
            inner = inner[flag.end():]
        if not all(self._text(params, k) for k in _PLACEHOLDER.findall(inner)):
            return ""
        return inner

    def argv(self, params: dict) -> list[str]:
        """模板 → argv。`[[...]]` 块按条件去留，空的 token 也丢掉。"""
        text = _COND.sub(lambda m: self._block(params, m.group(1)), str(self.template or ""))

        out = []
        for token in split_cmd(text):
            token = _PLACEHOLDER.sub(lambda m: self._text(params, m.group(1)), token)
            if token:
                out.append(token)
        return out

    def preview(self, params: dict) -> str:
        """给人看的命令行（带引号）。日志里那行 `$ ...` 就是这个。"""
        return " ".join(f'"{a}"' if " " in a else a for a in self.argv(params))

    # ---------------------------------------------------------------- 跑
    def run(self, params: dict, emit, cancel=None, procs: Procs | None = None,
            on_line=None, skip=None, throttle: float = 0.15) -> bool:
        """跑完返回 True/False。缺参数抛 ValueError（任务中心会记成 `[异常]`）。

        `on_line(line)` 返回 progress dict 就顺手推一次进度；返回 None 就只当日志。
        `skip(line)` 返回 True 的行不写进日志（`-progress` 那种键值刷屏），但仍然会先过
        `on_line` —— 过滤的是噪声，不是数据。
        """
        lack = self.missing(params)
        if lack:
            raise ValueError("还缺：" + "、".join(lack))

        argv = self.argv(params)
        if not argv:
            raise ValueError("命令是空的：模板里的占位符一个都没填上")

        runner = procs or Procs()
        last = [0.0]

        def tap(kind: str, text) -> None:
            if kind == "log":
                if on_line is not None:
                    try:
                        upd = on_line(str(text))
                    except Exception:  # noqa: BLE001  业务的正则不该把任务带崩
                        log.debug("on_line 抛异常", exc_info=True)
                        upd = None
                    # `{"overall": None}` 这种半边空的 dict 不能推：emit 会把 None 当 0，
                    # 进度条会被"没有百分比的那些行"打回原点。丢掉空字段，空了就整条不推。
                    if isinstance(upd, dict):
                        upd = {k: v for k, v in upd.items() if v is not None}
                    if upd:
                        now = time.monotonic()
                        if now - last[0] >= throttle or float(upd.get("overall") or 0) >= 1.0:
                            last[0] = now
                            emit("progress", upd)
                if skip is not None:
                    try:
                        if skip(str(text)):
                            return
                    except Exception:  # noqa: BLE001
                        log.debug("skip 抛异常", exc_info=True)
            emit(kind, text)

        code = runner.stream(argv, tap, cancel=cancel, cwd=self.cwd,
                             env=self.env, timeout=self.timeout)
        if cancel is not None and cancel.is_set():
            return False
        if code != 0:
            emit("log", f"[失败] 退出码 {code}")
            return False
        return True
