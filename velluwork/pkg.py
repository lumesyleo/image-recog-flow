"""包管理器：一个接口，几种实现。

抽象点只有四个，够覆盖「装东西」这件事的全过程：

    available()                在不在
    index_args()               换源要加什么参数
    install_cmd(specs)         怎么装
    cwd/python 这类环境差异     由调用方注入

加一个新生态（cargo、go、bun）就是写一个 40 行的类，不用碰界面、不用碰任务中心。
Python 侧内置 uv 和 pip，优先 uv——它装得快，而且 `uv pip install --python <exe>`
可以直接指定解释器，不必激活环境，这在「宿主本身就跑在某个 venv 里」的场景很关键。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .log import get

log = get("pkg")


class Provider:
    key = ""
    label = ""

    def available(self) -> str | None:
        raise NotImplementedError

    def index_args(self, index: str, timeout: int = 60, retries: int = 5) -> list[str]:
        raise NotImplementedError

    def install_cmd(self, specs: list[str], python: str | None = None) -> list[str]:
        raise NotImplementedError


class UvProvider(Provider):
    key = "uv"
    label = "uv"
    _flag: list[str] | None = None

    def available(self) -> str | None:
        return shutil.which("uv")

    def index_args(self, index: str, timeout: int = 60, retries: int = 5) -> list[str]:
        if UvProvider._flag is None:
            flag = ["--index-url"]
            try:
                import subprocess

                out = subprocess.run([self.available() or "uv", "pip", "install", "--help"],
                                     capture_output=True, text=True, timeout=20).stdout or ""
                if "--default-index" in out:
                    flag = ["--default-index"]
            except Exception:
                pass
            UvProvider._flag = flag
            log.debug("uv 索引参数：%s", flag[0])
        parts = urlsplit(index)
        args = [*UvProvider._flag, index]
        if parts.scheme == "http" and parts.hostname:
            args += ["--allow-insecure-host", parts.hostname]
        return args

    def install_cmd(self, specs: list[str], python: str | None = None) -> list[str]:
        exe = self.available() or "uv"
        cmd = [exe, "pip", "install"]
        if python:
            cmd += ["--python", python]
        return cmd + list(specs)


class PipProvider(Provider):
    key = "pip"
    label = "pip"

    def available(self) -> str | None:
        return sys.executable

    def index_args(self, index: str, timeout: int = 60, retries: int = 5) -> list[str]:
        parts = urlsplit(index)
        args = ["--index-url", index, "--timeout", str(timeout), "--retries", str(retries)]
        if parts.scheme == "http" and parts.hostname:
            args += ["--trusted-host", parts.hostname]
        return args

    def install_cmd(self, specs: list[str], python: str | None = None) -> list[str]:
        return [python or sys.executable, "-m", "pip", "install", *specs]


PROVIDERS: list[Provider] = [UvProvider(), PipProvider()]


def best() -> Provider:
    for p in PROVIDERS:
        if p.available():
            return p
    return PipProvider()


class Packages:
    """装配在 Studio 上的「装东西」入口。"""

    def __init__(self, studio, python: str | None = None) -> None:
        self.studio = studio
        self.python = python or sys.executable

    @property
    def provider(self) -> Provider:
        return best()

    def args(self, index: str | None = None) -> list[str]:
        url = index
        if url is None and "pypi" in self.studio.mirrors.channels:
            url = self.studio.mirrors.value("pypi")
        timeout = int(self.studio.settings.get("pkg_timeout", 60))
        retries = int(self.studio.settings.get("pkg_retries", 5))
        return self.provider.index_args(url, timeout, retries) if url else []

    def versions(self, name: str, index: str | None = None) -> list[str]:
        from .updates import index_versions
        url = index or (self.studio.mirrors.value("pypi")
                        if "pypi" in self.studio.mirrors.channels else "")
        return index_versions(url, name)

    def install(self, specs: list[str], emit, cancel=None, index: str | None = None) -> bool:
        if not specs:
            return True
        provider = self.provider
        cmd = provider.install_cmd([*self.args(index), *specs], self.python)
        emit("log", f"用 {provider.label} 安装：{' '.join(specs)}")
        code = self.studio.proc.stream(cmd, emit, cancel, cwd=self.studio.paths.root)
        if code != 0:
            emit("log", f"[失败] {provider.label} 返回 {code}")
        return code == 0

    def install_local(self, path: str | Path, emit, cancel=None) -> bool:
        return self.install(["-e", str(path)], emit, cancel)


def install_git(studio, repo: str, emit, cancel=None, name: str | None = None) -> bool:
    """从 git 装一个包，并让反代前缀也能生效。

    反代只认 https://github.com/… 这种直链，而 pip/uv 是自己在内部调 git 的，
    没法给它加 -c 参数。用 GIT_CONFIG_COUNT 把 insteadOf 塞进环境变量，
    子进程里的 git 会读到，用户全局配置不受影响。
    """
    provider = best()
    url = repo if repo.startswith(("http", "git@")) else f"https://github.com/{repo}"
    if not url.endswith(".git"):
        url = url.rstrip("/")
    dist = name or url.rstrip("/").split("/")[-1].replace(".git", "")
    spec = f"{dist} @ git+{url}"
    emit("log", f"从 git 安装 {dist}：{url}")

    env = {}
    proxy = studio.mirrors.value("github") if "github" in studio.mirrors.channels else ""
    if proxy:
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{proxy}https://github.com/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/",
        }
        emit("log", f"GitHub 反代已挂上：{proxy}")

    if provider.key == "uv":
        cmd = [provider.available() or "uv", "pip", "install", "--python", sys.executable,
               *studio.packages.args(), "--reinstall-package", dist, spec]
    else:
        cmd = [sys.executable, "-m", "pip", "install", *studio.packages.args(),
               "--force-reinstall", "--no-deps", spec]
    code = studio.proc.stream(cmd, emit, cancel, cwd=studio.paths.root, env=env)
    return code == 0
