"""可续传下载：Range 断点 + .part 落盘 + 字节级进度。

为什么不用现成库：
  - `hf_hub_download` 自带续传，但进度被包在 tqdm 里，界面只拿得到「第几个文件」；
  - requests 没有断点，要自己拼 Range；
  - 而这个东西的全部难点就是 Range 的三种回包（206 / 200 / 416）和断点文件的命名。

所以自己写，一共 150 行，反而比接一个库更可控：进度能精确到字节，速度能显示，
中断后点同一个按钮就是续传，不需要任何「是否继续」的弹窗。

断点文件名带 sha1 前缀，是因为一批文件里经常有同名文件（四个仓库都有 model.safetensors），
不加前缀会互相覆盖——这个 bug 在原项目里真实发生过。
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .files import human_size
from .log import get

log = get("download")

CHUNK = 256 * 1024
UA = "velluwork-kit/downloader"


@dataclass
class Task:
    url: str
    dest: Path
    label: str = ""
    size: int | None = None
    key: str = ""

    def part(self, tmp_dir: Path) -> Path:
        raw = self.key or str(self.dest)
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
        return tmp_dir / f"{digest}-{self.dest.name}.part"


@dataclass
class Progress:
    overall: float = 0.0
    overall_text: str = ""
    current: float = 0.0
    current_text: str = ""
    speed: float = 0.0
    extra: dict = field(default_factory=dict)


def _request(url: str, method: str = "GET", headers: dict | None = None) -> urllib.request.Request:
    req = urllib.request.Request(url, method=method)
    req.add_header("User-Agent", UA)
    req.add_header("Accept-Encoding", "identity")   # 关掉压缩，Range 才对得上字节
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    return req


def probe_size(url: str, timeout: float = 15.0) -> int | None:
    try:
        with urllib.request.urlopen(_request(url, "HEAD"), timeout=timeout) as resp:
            raw = resp.headers.get("Content-Length")
            return int(raw) if raw and raw.isdigit() else None
    except Exception as exc:  # noqa: BLE001
        log.debug("HEAD 失败 %s：%s", url, exc)
        return None


class _Speed:
    """滑动窗口测速。瞬时速度会让进度条上的数字乱跳，取 2 秒窗口。"""

    def __init__(self, window: float = 2.0) -> None:
        self.window = window
        self.samples: list[tuple[float, int]] = []

    def add(self, done: int) -> float:
        now = time.monotonic()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.window:
            self.samples.pop(0)
        t0, d0 = self.samples[0]
        dt = now - t0
        return (done - d0) / dt if dt > 0.2 else 0.0


class Downloads:
    def __init__(self, studio) -> None:
        self.studio = studio

    # ---------- 单文件 ----------
    def fetch(self, task: Task, report=None, cancel: threading.Event | None = None,
              timeout: float = 30.0, retries: int = 4,
              overall_total: int | None = None, overall_base: int = 0,
              title: str = "") -> bool:
        tmp_dir = self.studio.paths.tmp
        dest = task.dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = task.part(tmp_dir)
        part.parent.mkdir(parents=True, exist_ok=True)

        total = task.size
        if total is None:
            total = probe_size(task.url, timeout=min(timeout, 20))

        have = part.stat().st_size if part.exists() else 0
        if total is not None and have > total:
            part.unlink(missing_ok=True)
            have = 0
        if total is not None and have == total and have > 0:
            os.replace(part, dest)
            log.info("已有完整分片，直接落盘：%s", dest.name)

        speed = _Speed()
        state = {"last": 0.0}

        def emit(cur: int, force: bool = False) -> None:
            if report is None:
                return
            now = time.monotonic()
            if not force and now - state["last"] < 0.15:
                return
            state["last"] = now
            bps = speed.add(cur)
            cur_frac = (cur / total) if total else 0.0
            if overall_total:
                frac = min(1.0, (overall_base + cur) / overall_total)
                overall_text = f"{title} · {human_size(overall_base + cur)} / {human_size(overall_total)}"
            else:
                frac = 0.0
                overall_text = title
            cur_text = f"{task.label or dest.name} · {human_size(cur)}"
            if total:
                cur_text += f" / {human_size(total)}"
            if bps:
                cur_text += f" · {human_size(bps)}/s"
            report(Progress(overall=frac, overall_text=overall_text,
                            current=min(1.0, cur_frac), current_text=cur_text, speed=bps))

        for attempt in range(1, max(1, retries) + 1):
            if cancel is not None and cancel.is_set():
                emit(have, force=True)
                return False
            try:
                headers = {"Range": f"bytes={have}-"} if have else {}
                with urllib.request.urlopen(_request(task.url, "GET", headers), timeout=timeout) as resp:
                    mode = "ab"
                    if resp.status == 200:
                        if have:
                            log.info("%s 不支持断点，从头下载", dest.name)
                            have = 0
                        mode = "wb"
                    elif resp.status == 206:
                        cr = resp.headers.get("Content-Range") or ""
                        m = cr.rpartition("/")[2].strip()
                        if m.isdigit():
                            total = int(m)
                    else:
                        raise OSError(f"HTTP {resp.status}")

                    t0 = time.monotonic()
                    with open(part, mode) as fh:
                        while True:
                            if cancel is not None and cancel.is_set():
                                fh.flush()
                                emit(have, force=True)
                                log.info("已取消，保留断点：%s（%s）", dest.name, human_size(have))
                                return False
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            fh.write(chunk)
                            have += len(chunk)
                            emit(have)
                    emit(have, force=True)

                if total is not None and have != total:
                    raise OSError(f"文件不完整：{have}/{total}")
                if total is None and have == 0:
                    raise OSError("下载到 0 字节")
                os.replace(part, dest)
                elapsed = max(0.001, time.monotonic() - t0)
                log.info("下载完成 %s · %s / %.1fs（%.1f MB/s）",
                         dest.name, human_size(have), elapsed, have / elapsed / 1048576)
                return True
            except Exception as exc:  # noqa: BLE001
                last = f"{type(exc).__name__}：{exc}"
                log.warning("下载失败 %s（第 %d/%d 次）：%s", dest.name, attempt, retries, last)
                if cancel is not None and cancel.is_set():
                    return False
                if attempt >= retries:
                    return False
                wait = min(8.0, 2.0 ** (attempt - 1))   # 1s → 2s → 4s，期间不清断点
                if report is not None:
                    report(Progress(overall=0.0, overall_text=title, current=0.0,
                                    current_text=f"{task.label or dest.name} · 失败，{wait:.0f}s 后重试：{last}"))
                for _ in range(int(wait * 10)):
                    if cancel is not None and cancel.is_set():
                        return False
                    time.sleep(0.1)
                have = part.stat().st_size if part.exists() else 0
        return False

    # ---------- 批量 ----------
    def fetch_many(self, tasks: list[Task], emit=None, cancel=None,
                   timeout: float = 30.0, retries: int = 4, title: str = "下载") -> bool:
        """逐个下载，共用一条总进度条。中途失败就停，已下完的不重下。"""
        for t in tasks:
            if t.size is None:
                t.size = probe_size(t.url, timeout=min(timeout, 20))
        known = [t.size for t in tasks]
        total = sum(s for s in known if s) if all(known) else None
        base = 0
        for i, task in enumerate(tasks, start=1):
            if cancel is not None and cancel.is_set():
                return False
            head = f"{title} {i}/{len(tasks)}"
            if emit is not None:
                emit({"overall": (base / total) if total else (i - 1) / max(1, len(tasks)),
                      "overall_text": f"{head} · {task.label or task.dest.name}",
                      "current": 0.0, "current_text": f"{task.label or task.dest.name} · 准备中"})
            ok = self.fetch(
                task,
                report=(lambda p: emit({"overall": p.overall, "overall_text": p.overall_text,
                                        "current": p.current, "current_text": p.current_text}))
                if emit else None,
                cancel=cancel, timeout=timeout, retries=retries,
                overall_total=total, overall_base=base, title=head,
            )
            if not ok:
                return False
            base += (task.size or 0)
            if emit is not None:
                fixed = base if total else i
                denom = total if total else len(tasks)
                emit({"overall": min(1.0, fixed / denom) if denom else 0.0,
                      "overall_text": f"{head} · 已完成",
                      "current": 1.0, "current_text": f"{task.label or task.dest.name} · 完成"})
        return True

    # ---------- 断点管理 ----------
    def partial_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.studio.paths.tmp.glob("*.part") if p.is_file())

    def clear_partials(self) -> int:
        freed = 0
        for p in self.studio.paths.tmp.glob("*.part"):
            try:
                freed += p.stat().st_size
                p.unlink()
            except Exception:
                log.debug("删除分片失败：%s", p, exc_info=True)
        return freed
