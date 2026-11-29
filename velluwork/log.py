"""日志：终端给人看，文件给事后查。

界面上的日志走 view 的日志环（见 view.py），这里只负责进程自身的记录。
两个通道职责不同：界面日志会随任务重放，文件日志要保留完整回溯。
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

_CONFIGURED = False
_FILE: Path | None = None


class _Short(logging.Formatter):
    """终端：只留时间、级别、消息，不刷模块路径。"""

    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%H:%M:%S", time.localtime(record.created))
        return f"{ts} {record.levelname[0]} {record.getMessage()}"


class _Full(logging.Formatter):
    """文件：带进程/线程名，出错时带完整 traceback。"""

    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        head = f"{ts}.{int(record.msecs):03d} {record.levelname:<7} [{record.name}] "
        msg = record.getMessage()
        if record.exc_info:
            msg += "\n" + self.formatException(record.exc_info)
        return head + msg


def setup(log_dir: Path | None = None, verbose: bool = False, to_file: bool = True,
          name: str = "velluwork") -> Path | None:
    """配置根 logger。重复调用是幂等的（用于测试里多次建 Studio）。"""
    global _CONFIGURED, _FILE
    root = logging.getLogger("studio")
    root.setLevel(logging.DEBUG)

    if _CONFIGURED:
        for h in list(root.handlers):
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setLevel(logging.DEBUG if verbose else logging.INFO)
        return _FILE

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(_Short())
    root.addHandler(console)

    if to_file and log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"{name}-{time.strftime('%Y%m%d')}.log"
        fh = logging.FileHandler(path, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(_Full())
        root.addHandler(fh)
        _FILE = path

    root.propagate = False
    _CONFIGURED = True
    return _FILE


def get(name: str) -> logging.Logger:
    return logging.getLogger(f"studio.{name}")


def log_file() -> Path | None:
    return _FILE
