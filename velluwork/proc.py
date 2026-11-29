"""子进程：把 pip / uv / npm / ffmpeg 的输出实况转成日志，退出时能整棵树掐掉。

两件小事容易被忽略：
  1. Windows 上 `CREATE_NO_WINDOW` 不加的话，每起一次子进程就闪一个黑框。
  2. 强杀要杀进程树。`uv` 自己会再拉子进程，只终止父进程等于没杀，包还在装。
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .log import get

log = get("proc")

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _flags() -> int:
    return _CREATE_NO_WINDOW


def which(cmd: str) -> str | None:
    return shutil.which(cmd)


def split_cmd(line: str) -> list[str]:
    """把一行命令拆成参数，Windows 路径不会被吃掉。

    为什么不能用 shlex：`shlex.split(r'llama-server -m "D:\\模型\\a.gguf"')` 会把反斜杠
    当转义符，`\\模` 变成一个字符，路径直接坏掉。所以只认双引号分组，其余原样保留。
    """
    return [m.group(1) if m.group(1) is not None else m.group(2)
            for m in re.finditer(r'"([^"]*)"|(\S+)', str(line or ""))]


def run(cmd: list[str], timeout: float = 8.0, cwd: Path | None = None) -> str | None:
    """跑一条短命令，返回 stdout；失败返回 None。用于探测，不用于安装。"""
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            cwd=str(cwd) if cwd else None, creationflags=_flags(),
        )
        if out.returncode == 0:
            return (out.stdout or "").strip()
    except Exception:
        pass
    return None


class Procs:
    """登记所有由本程序拉起的长命令，供强制停止统一清理。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: set = set()

    def stream(self, cmd: list[str], emit, cancel=None, cwd: Path | None = None,
               env: dict | None = None, timeout: float | None = None,
               on_line=None) -> int:
        """逐行转发输出。返回退出码；命令不存在返回 127。

        on_line 给了就逐行交给它，否则进全局日志。终端面板用它把输出收进自己的框里，
        而不是让 `pip install` 的几百行淹掉日志——命令行本身和错误摘要仍旧写日志。
        """
        shown = " ".join(f'"{c}"' if " " in c else c for c in cmd)
        emit("log", f"$ {shown}")
        full_env = dict(os.environ)
        full_env.update(env or {})
        full_env.setdefault("PYTHONUNBUFFERED", "1")
        full_env.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                cwd=str(cwd) if cwd else None, env=full_env, creationflags=_flags(),
            )
        except FileNotFoundError:
            emit("log", f"[失败] 找不到命令：{cmd[0]}")
            return 127
        except Exception as exc:  # noqa: BLE001
            emit("log", f"[失败] 无法启动 {cmd[0]}：{exc}")
            return 126

        with self._lock:
            self._active.add(proc)

        # 读输出放在独立线程、用队列递回来，主循环 0.2 秒醒一次。
        # 不能直接 `for line in proc.stdout`：那是阻塞读，子进程一声不吭的时候
        # （pip 解析依赖、ffmpeg 卡在网络上）「取消」要等到它下一次输出才生效，
        # 用户点了按钮看着像没反应。
        lines: queue.Queue = queue.Queue()
        deadline = None if timeout is None else time.monotonic() + timeout

        def reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lines.put(line)
            except Exception:  # noqa: BLE001  进程被杀时管道会抛，属正常
                pass
            finally:
                lines.put(None)

        threading.Thread(target=reader, daemon=True,
                         name=f"stream-{Path(cmd[0]).name}").start()
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    self._kill(proc)
                    emit("log", "已取消。")
                    break
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    if deadline is not None and time.monotonic() > deadline:
                        self._kill(proc)
                        emit("log", f"[失败] 命令超时（{timeout}s）")
                        break
                    continue
                if line is None:
                    break
                text = line.rstrip()
                if text:
                    if on_line is not None:
                        on_line(text)
                    else:
                        emit("log", text)
        finally:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._kill(proc)
            with self._lock:
                self._active.discard(proc)
        return proc.returncode if proc.returncode is not None else -1

    def spawn(self, cmd: list[str], sink=None, cwd: Path | None = None,
              env: dict | None = None, name: str = "") -> subprocess.Popen | None:
        """起一个**常驻**进程，输出逐行进 sink，立刻返回。不占任务槽。

        和 stream() 的分工：stream 是「跑完才继续」的短命令（pip、ffmpeg）；
        spawn 是「一直跑着」的服务（llama-server、vite、watcher）。后者要是塞进任务里，
        任务就永远不结束，界面也永远显示「运行中」。

        登记进 _active，退出程序时 kill_all() 会一并清掉，不留孤儿进程。
        """
        shown = " ".join(f'"{c}"' if " " in c else c for c in cmd)
        full_env = dict(os.environ)
        full_env.update(env or {})
        full_env.setdefault("PYTHONUNBUFFERED", "1")
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                cwd=str(cwd) if cwd else None, env=full_env, creationflags=_flags(),
            )
        except FileNotFoundError:
            if sink:
                sink(f"[失败] 找不到命令：{cmd[0]}")
            return None
        except Exception as exc:  # noqa: BLE001
            if sink:
                sink(f"[失败] 无法启动 {cmd[0]}：{exc}")
            return None

        with self._lock:
            self._active.add(proc)
        if sink:
            sink(f"$ {shown}")

        def pump() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    text = line.rstrip()
                    if text and sink:
                        sink(text)
            except Exception:
                log.debug("读取子进程输出失败", exc_info=True)
            finally:
                with self._lock:
                    self._active.discard(proc)
                if sink:
                    sink(f"[进程退出] {name or cmd[0]} · 退出码 {proc.poll()}")

        threading.Thread(target=pump, daemon=True,
                         name=f"spawn-{name or Path(cmd[0]).name}").start()
        return proc

    @staticmethod
    def alive(proc) -> bool:
        return proc is not None and proc.poll() is None

    def kill(self, proc) -> bool:
        """掐掉一个 spawn 出来的进程（连同它的子进程）。"""
        if proc is None:
            return False
        try:
            if proc.poll() is None:
                self._kill(proc)
            return True
        except Exception:
            log.debug("终止进程失败", exc_info=True)
            return False

    def kill_all(self) -> int:
        with self._lock:
            procs = list(self._active)
        killed = 0
        for proc in procs:
            try:
                if proc.poll() is not None:
                    continue
                self._kill(proc)
                killed += 1
            except Exception:
                log.exception("终止子进程失败：%s", getattr(proc, "pid", "?"))
        return killed

    @staticmethod
    def _kill(proc) -> None:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, creationflags=_CREATE_NO_WINDOW)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        except Exception:
            log.debug("终止进程异常", exc_info=True)
