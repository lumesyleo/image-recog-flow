"""文件：格式化、扫描、打开、类型判断。

「打开目录」在三个平台上是三条命令，写一次就够了。
「扫描目录」要能按扩展名过滤，因为拖一个素材目录进来时，里面 90% 是与任务无关的文件。
"""

from __future__ import annotations

import mimetypes
import os
import subprocess
import sys
from pathlib import Path

AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aiff", ".aif", ".opus", ".wma")
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".flv")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".avif")
TEXT_EXTS = (".txt", ".md", ".json", ".csv", ".log", ".yaml", ".yml", ".toml")


def human_size(num: float) -> str:
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit in ("B", "KB") else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def human_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    m, s = divmod(int(round(seconds)), 60)
    if m < 60:
        return f"{m} 分 {s:02d} 秒"
    h, m = divmod(m, 60)
    return f"{h} 小时 {m:02d} 分"


def scan(root: str | os.PathLike, exts: tuple[str, ...] | None = None,
         recursive: bool = True) -> list[Path]:
    """收集文件。root 本身是文件时只看它自己。

    `recursive=False` 只看这一层——批量工具（一批截图、一批票据）通常只要顶层，
    递归会把素材库的子目录、备份目录一起卷进来。
    """
    base = Path(root).expanduser()
    if base.is_file():
        return [base] if (not exts or base.suffix.lower() in exts) else []
    if not base.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(base.rglob("*") if recursive else base.iterdir()):
        if p.is_file() and (not exts or p.suffix.lower() in exts):
            out.append(p)
    return out


def open_path(path: str | os.PathLike) -> None:
    """在文件管理器里定位。目录就打开它，文件就打开所在目录。"""
    p = Path(path).expanduser()
    target = p if p.is_dir() else p.parent
    if not target.exists():
        raise FileNotFoundError(f"路径不存在：{target}")
    if os.name == "nt":
        os.startfile(str(target))  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def mime_of(path: str | os.PathLike) -> str:
    guess, _ = mimetypes.guess_type(str(path))
    return guess or "application/octet-stream"


def stem_safe(name: str, fallback: str = "file") -> str:
    """只留文件名部分，挡掉 ../ 和绝对路径。"""
    base = os.path.basename(str(name).replace("\\", "/")).strip()
    base = base.replace("\x00", "")
    return base or fallback
