"""文件：格式化、扫描、打开、类型判断。

「打开目录」在三个平台上是三条命令，写一次就够了。
「扫描目录」要能按扩展名过滤，因为拖一个素材目录进来时，里面 90% 是与任务无关的文件。
"""

from __future__ import annotations

import mimetypes
import os
import shutil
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


def browse(path: str | os.PathLike = "", *, folders_only: bool = True,
           protect: tuple = ()) -> dict:
    """列一层目录给「选择文件夹」用。纯函数，不碰 Studio，可单独剥壳测试。

    只列一层、不递归：选目录是一次点一级的事，一次塞几千个子目录反而没法选。
    返回 `{"path": 当前目录, "parent": 上级或空, "entries": [{"name","path","dir"}]}`。
    目录排前面、按名字排；`folders_only=False` 时把文件也列上（选文件用）。
    坏路径退回 fallback，不让界面因为一个手输的旧路径就崩掉。

    额外带两个字段：`can_remove`（当前目录能不能删）和 `reason`（不能删的原因）。
    前端据此决定「删除此目录」按钮是给还是不给——护栏在后端，前端只是照着显示。
    """
    raw = str(path or "").strip()
    p = Path(raw).expanduser() if raw else Path.cwd()
    if p.is_file():
        p = p.parent
    if not p.is_dir():
        p = Path.cwd()
    try:
        p = p.resolve()
    except OSError:
        p = Path.cwd()

    entries: list[dict] = []
    try:
        for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if child.name.startswith("."):
                continue
            is_dir = child.is_dir()
            if not is_dir and folders_only:
                continue
            try:
                resolved = child.resolve()
            except OSError:
                resolved = child
            entries.append({"name": child.name, "path": str(resolved), "dir": is_dir})
    except OSError:
        pass

    parent = p.parent if p.parent != p else None
    can, why = removable(p, protect=protect)
    return {
        "path": str(p),
        "parent": str(parent) if parent else "",
        "entries": entries,
        "can_remove": can,
        "reason": why,
    }


# ---------------------------------------------------------------- 目录的写操作

def _norm(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p


def _under(child: Path, parent: Path) -> bool:
    """child 是否在 parent 之内（含相等）。跨盘符时返回 False，不抛异常。"""
    try:
        child.relative_to(parent)
        return True
    except (ValueError, OSError):
        return False


def protected_roots() -> list[Path]:
    """删目录时不能碰的地方。

    规则只有一条：**要删的目录不能包含下面任何一条**（相等也算）。
    这样「用户家目录里的某个文件夹」能删，「家目录本身」「家目录的上级」不能删。
    """
    out: list[Path] = []
    home = Path.home()
    out.append(home)
    if home.parent != home:
        out.append(home.parent)
    out.append(Path(sys.prefix))
    out.append(Path(sys.base_prefix))
    for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData", "SystemRoot", "windir"):
        val = os.environ.get(key)
        if val:
            out.append(Path(val))
    if os.name != "nt":
        for x in ("/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot",
                  "/dev", "/proc", "/sys", "/var", "/opt", "/root",
                  "/Users", "/Applications", "/System", "/Library", "/Volumes"):
            out.append(Path(x))
    return out


def removable(path: str | os.PathLike, *, protect: tuple = ()) -> tuple[bool, str]:
    """这个目录能不能删。返回 (能不能, 不能的原因)。"""
    p = _norm(Path(path).expanduser())
    if not p.exists():
        return False, "目录不存在"
    if not p.is_dir():
        return False, "这不是目录"
    if p.is_symlink():
        return False, "这是软链接，不动它"
    if p.parent == p:
        return False, "这是磁盘根目录，不能删"
    if os.path.ismount(str(p)):
        return False, "这是挂载点，不动它"
    for q in protected_roots():
        if _under(q, p):
            return False, f"里面放着系统或用户目录（{q}），不能删"
    targets = [Path.cwd()] + [Path(x) for x in protect if x]
    for q in targets:
        q = _norm(q)
        if _under(q, p):
            return False, f"删了会连带干掉 {q}"
    return True, ""


def make_dir(parent: str | os.PathLike, name: str) -> str:
    """在 parent 下新建目录，返回新目录的绝对路径。

    名字只能是名字：不给 `/`、不给 `..`、不给控制字符、不给 Windows 保留名。
    建目录是小事，但它是往磁盘上写东西，入口得收紧。
    """
    base = Path(parent).expanduser()
    raw = str(name or "").strip()
    if not raw:
        raise ValueError("名字不能为空")
    if raw in (".", ".."):
        raise ValueError("名字不能是 . 或 ..")
    if "/" in raw or "\\" in raw:
        raise ValueError("名字里不能带路径分隔符")
    if len(raw) > 120:
        raise ValueError("名字太长了")
    if any(ord(c) < 32 for c in raw):
        raise ValueError("名字里不能有控制字符")
    if os.name == "nt":
        stem = raw.split(".")[0].upper()
        if stem in {"CON", "PRN", "AUX", "NUL"} or (
                len(stem) == 4 and stem[:3] in {"COM", "LPT"} and stem[3].isdigit()):
            raise ValueError(f"「{raw}」是 Windows 保留名，换一个")
    target = base / raw
    if target.exists():
        raise FileExistsError(f"已经有同名的了：{raw}")
    target.mkdir(exist_ok=False)
    return str(target.resolve())


def remove_dir(path: str | os.PathLike, *, recursive: bool = False,
               dry_run: bool = False, protect: tuple = ()) -> dict:
    """删目录。空目录直接删；非空目录要显式 recursive 才动。

    返回 `{"removed": 路径, "items": 项数}`；
    非空且没给 recursive 时返回 `{"needs_confirm": True, "items": n}`，
    由界面拿去做二次确认——不确认就不删。
    `dry_run=True` 时只报情况、不动任何东西：界面先问一句「这目录里有几项」。
    """
    p = _norm(Path(path).expanduser())
    ok, why = removable(p, protect=protect)
    if not ok:
        return {"error": why}
    try:
        entries = list(p.iterdir())
    except OSError as exc:
        return {"error": f"读不了这个目录：{exc}"}
    if dry_run:
        return {"items": len(entries), "can_remove": True,
                "message": (f"这个目录里有 {len(entries)} 项，删掉就没了。"
                            if entries else "这个目录是空的。")}
    if entries and not recursive:
        return {"needs_confirm": True, "items": len(entries),
                "message": f"这个目录里有 {len(entries)} 项，删掉就没了。"}
    try:
        if entries:
            shutil.rmtree(p)
        else:
            p.rmdir()
    except OSError as exc:
        return {"error": f"删不掉：{exc}"}
    return {"removed": str(p), "items": len(entries)}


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
