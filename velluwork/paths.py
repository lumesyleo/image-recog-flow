"""目录约定：工作目录之内的东西一律可推导，不写死绝对路径。

工作目录的判定顺序：
  1. 显式传入 root
  2. 环境变量 VELLUWORK_HOME
  3. 从当前目录向上找 pyproject.toml / package.json / .git
  4. 当前目录

后三条是为了「把 velluwork-kit 拖进项目里就能跑」，不需要任何配置。
"""

from __future__ import annotations

import os
from pathlib import Path


class Paths:
    def __init__(self, root: str | os.PathLike | None = None, env_var: str = "VELLUWORK_HOME") -> None:
        self.root = self._resolve(root, env_var)
        self._ensured: set[Path] = set()
        # root 之外还允许下载的目录。产物目录常常是用户自己挑的（D:\输出、移动硬盘），
        # 不在项目里；写死「只能下 root 内的文件」会让「点开结果」直接 403。
        self._allowed: list[Path] = []

    @staticmethod
    def _resolve(root, env_var) -> Path:
        if root:
            return Path(root).expanduser().resolve()
        env = os.environ.get(env_var)
        if env:
            return Path(env).expanduser().resolve()
        here = Path.cwd().resolve()
        for parent in (here, *here.parents):
            if any((parent / m).exists() for m in ("pyproject.toml", "package.json", ".git")):
                return parent
        return here

    # ---------- 固定目录 ----------
    def ensure(self, path: Path) -> Path:
        if path not in self._ensured:
            path.mkdir(parents=True, exist_ok=True)
            self._ensured.add(path)
        return path

    @property
    def state(self) -> Path:
        """运行状态：任务快照之类，可以随时删。"""
        return self.ensure(self.root / ".state")

    @property
    def cache(self) -> Path:
        return self.ensure(self.root / ".cache")

    @property
    def tmp(self) -> Path:
        """未下完的分片。和成品分开，一眼能看出哪些没下完。"""
        return self.ensure(self.root / ".cache" / "partial")

    @property
    def wheels(self) -> Path:
        return self.ensure(self.root / ".cache" / "wheels")

    @property
    def logs(self) -> Path:
        return self.ensure(self.root / "logs")

    @property
    def input(self) -> Path:
        return self.ensure(self.root / "input")

    @property
    def output(self) -> Path:
        return self.ensure(self.root / "output")

    @property
    def models(self) -> Path:
        return self.ensure(self.root / "models")

    # ---------- 路径安全 ----------
    def allow(self, path: str | os.PathLike | None) -> "Paths":
        """额外放行一个目录（只用于 /api/file 下载，不影响别处）。

        典型用法：`st.paths.allow(settings.get("output_dir"))`——用户把产物放到
        `D:/输出` 时，结果卡片的下载链接才打得开。传 None/空串安全忽略。
        """
        raw = str(path or "").strip()
        if not raw:
            return self
        try:
            p = Path(raw).expanduser().resolve()
        except OSError:
            return self
        if p.is_dir() and p not in self._allowed:
            self._allowed.append(p)
        return self

    def contains(self, path: str | os.PathLike) -> bool:
        try:
            p = Path(path).expanduser().resolve()
        except OSError:
            return False
        for base in (self.root, *self._allowed):
            try:
                p.relative_to(base)
                return True
            except ValueError:
                continue
        return False

    def resolve(self, path: str | os.PathLike) -> Path:
        return Path(path).expanduser().resolve()
