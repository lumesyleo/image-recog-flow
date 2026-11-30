"""环境自检：一行一个「装没装对」。

原则只有一条：**自检不要 import 重库**。
`import torch` 在 Windows 上要 2–15 秒，页面首屏就会干等。所以版本读包元数据
（毫秒级），显卡读 nvidia-smi 的 CSV 输出，两者都不加载模型运行时。
真正需要「能不能用」的时候（比如装完验证）再真导入一次——那时多等几秒是应该的。

检查项是一个注册表，不是一堆硬编码：加一项就是 add()，可以带一个修复动作，
界面会自动给它配一个按钮。这样「缺什么点什么」是数据驱动的，不是 if-else 堆出来的。
"""

from __future__ import annotations

import importlib.metadata as md
import os
import platform
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .files import human_size
from .log import get
from .panels import ChecksPanel
from .proc import run

log = get("env")

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    key: str
    label: str
    status: str
    detail: str
    action: str | None = None
    action_label: str = ""
    tag: str = ""


# ---------------------------------------------------------------- 现成的探针
def check_python() -> tuple[str, str]:
    return OK, f"{platform.python_version()} · {sys.prefix}"


def check_command(cmd: str, label: str | None = None, hint: str = "") -> tuple[str, str]:
    path = shutil.which(cmd)
    if path:
        return OK, path
    return WARN, f"未找到 {cmd}" + (f"：{hint}" if hint else "")


def check_package(name: str, label: str | None = None) -> tuple[str, str]:
    try:
        return OK, f"v{md.version(name)}"
    except Exception:
        return FAIL, "未安装"


def check_gpu() -> tuple[str, str]:
    out = run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
               "--format=csv,noheader,nounits"], timeout=6)
    if not out:
        return WARN, "未检测到 NVIDIA 显卡（会用 CPU）"
    first = [p.strip() for p in out.splitlines()[0].split(",")]
    if len(first) >= 3:
        return OK, f"{first[0]} · {first[1]} MiB · 驱动 {first[2]}"
    return OK, out.splitlines()[0].strip()


def check_disk(path: str | os.PathLike, min_free_gb: float = 5.0) -> tuple[str, str]:
    try:
        usage = shutil.disk_usage(str(path))
        free = usage.free / (1024 ** 3)
        status = OK if free >= min_free_gb else WARN
        return status, f"剩余 {free:.1f} GB" + ("" if status == OK else f"（建议 ≥ {min_free_gb:.0f} GB）")
    except Exception as exc:  # noqa: BLE001
        return WARN, f"无法读取磁盘信息：{exc}"


def check_writable(path: str | os.PathLike) -> tuple[str, str]:
    try:
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return OK, str(p)
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"不可写：{exc}"


def check_size(path: str | os.PathLike, label: str = "体积") -> tuple[str, str]:
    total = 0
    for p in Path(path).rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return OK, f"{label} {human_size(total)}"


# ---------------------------------------------------------------- 模块
class Checks:
    def __init__(self, studio, title: str = "环境自检", col: str = "left",
                 pid: str = "checks", page: str = "") -> None:
        self.studio = studio
        self._specs: list[tuple[str, str, object, str, tuple | None]] = []
        self.panel = ChecksPanel(studio, pid, title=title, col=col, actions=[
            {"id": "checks:refresh", "label": "重新检测", "icon": "bi-arrow-clockwise", "style": "ghost"},
        ], page=page)
        studio.view.add_panel(self.panel)
        studio.action("checks:refresh", lambda params: (self.refresh(), {"toast": "已重新检测"})[1])

    def add(self, key: str, label: str, fn, action: str | None = None,
            action_label: str = "修复", tag: str = "") -> "Checks":
        """fn() 返回 (status, detail)；抛异常视为 fail，但不会打断整批检测。"""
        self._specs.append((key, label, fn, tag, (action, action_label) if action else None))
        return self

    def refresh(self) -> list[Check]:
        items = []
        for key, label, fn, tag, fix in self._specs:
            try:
                res = fn()
                if isinstance(res, Check):
                    c = res
                else:
                    status, detail = res
                    c = Check(key, label, status, detail, tag=tag)
            except Exception as exc:  # noqa: BLE001
                c = Check(key, label, FAIL, f"检测失败：{type(exc).__name__}：{exc}", tag=tag)
            if fix:
                c.action, c.action_label = fix
            items.append(c)

        rows = []
        for c in items:
            row = {"key": c.key, "label": c.label, "status": c.status, "detail": c.detail}
            if c.tag:
                row["tag"] = c.tag
            if c.action:
                row["action"] = c.action
                row["action_label"] = c.action_label
            rows.append(row)
        self.panel.set_items(rows)
        bad = sum(1 for c in items if c.status != OK)
        self.panel.note = "全部就绪" if not bad else f"{bad} 项待处理"
        self.panel.bump()
        log.info("自检：%d 项 · %d 项需要注意", len(items), bad)
        for c in items:
            if c.status != OK:
                log.debug("  %s：%s", c.label, c.detail)
        self.last = items
        return items

    def collapsible(self, collapsed: bool = False, summary: str = "") -> "Checks":
        """折叠整块自检。侧栏放不下时用它换空间；有 fail 时前端会自己展开。"""
        self.panel.collapsible(collapsed=collapsed, summary=summary)
        return self

    # 便捷查询，供徽标使用
    def get(self, key: str) -> Check | None:
        for c in getattr(self, "last", []):
            if c.key == key:
                return c
        return None
