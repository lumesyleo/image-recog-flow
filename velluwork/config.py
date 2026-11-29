"""配置：一个 JSON 文件、一份默认值、一条「界面值先于配置文件」的规矩。

默认值的类型就是校验规则——int 就转 int，bool 就认 "true"/"1"，超范围就夹到区间里。
这样加一个设置项只需要在 defaults 里加一行，不用写第二处解析逻辑。

`absorb()` 解决的是原项目最坑的那个 bug：下拉框改完没点保存，安装动作读到的还是旧值，
界面显示南大镜像、命令里却是官方源。现在所有任务启动前都会先 absorb 一次表单，
并且把「自动同步了哪几项」写进日志，看得见就不算魔法。

`use_template()` 解决的是另一件事：配置该分两份存。仓库里放 `*.example.json`（出厂值，
已脱敏，能进版本库、能当说明文档读），本机第一次运行按它生成 `app_settings.json`，
后者写的是用户自己的路径和选择，`.gitignore` 只忽略后者。分不开的后果很具体：
要么把机器路径提交上去，要么干脆把配置文件全忽略、新用户打开全是代码里的默认值。
"""

from __future__ import annotations

import json
from pathlib import Path

from .log import get

log = get("config")


class Settings:
    def __init__(self, studio, defaults: dict, filename: str = "app_settings.json",
                 bounds: dict | None = None, template: str | None = None) -> None:
        self.studio = studio
        self.defaults = dict(defaults)
        self.bounds = dict(bounds or {})     # key -> (min, max)
        self.path: Path = studio.paths.root / filename
        self.fresh = not self.path.exists()   # 第一次运行（没有配置文件）
        self.data: dict = self.load()
        if template:
            self.use_template(template)

    # ---------- 读写 ----------
    def load(self) -> dict:
        data = dict(self.defaults)
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if k in self.defaults:
                            data[k] = self._coerce(k, v)
            except Exception:
                log.warning("配置文件解析失败，改用默认值：%s", self.path)
        return data

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
            log.debug("配置已保存：%s", self.path)
        except Exception:
            log.exception("配置保存失败")

    # ---------- 取值 ----------
    def __getitem__(self, key: str):
        return self.data.get(key, self.defaults.get(key))

    def get(self, key: str, default=None):
        v = self.data.get(key, self.defaults.get(key))
        return default if v is None else v

    def set(self, **kw) -> list[str]:
        changed = []
        for k, v in kw.items():
            if k not in self.defaults:
                self.defaults[k] = v
            v = self._coerce(k, v)
            if self.data.get(k) != v:
                self.data[k] = v
                changed.append(k)
        return changed

    def ensure(self, key: str, default) -> None:
        """组件在运行时补一个设置项（例如镜像通道绑定的地址键）。"""
        if key in self.defaults:
            return
        self.defaults[key] = default
        self.data[key] = self._coerce(key, self.data.get(key, default))
        self.save()

    def update_from_dict(self, values: dict) -> list[str]:
        return self.set(**{k: v for k, v in values.items() if k in self.defaults})

    def use_template(self, template: str | Path) -> list[str]:
        """首次运行时，按模板文件生成本机配置。

        模板（`app_settings.example.json`）只负责「有哪些项、出厂值长什么样」，
        **schema 仍以代码里的 defaults 为准**：模板多出来的键不认（防止旧模板带进
        已经删掉的项），少的键照旧用默认值。所以模板可以放心当文档读、随手改，
        改坏了最多是这次初始化少搬几项，不会让程序起不来。

        只在本地还没有配置文件时动手；生成本地文件后 `fresh` 仍为 True，
        这样紧随其后的 `seed_from()`（从旧版配置迁移）仍能覆盖模板值——
        真实用过的值优先于模板值。
        """
        if not self.fresh:
            return []
        p = Path(template)
        if not p.is_absolute():
            p = self.studio.paths.root / p
        if not p.exists():
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            log.warning("配置模板解析失败，改用代码默认值：%s", p)
            return []
        if not isinstance(raw, dict):
            return []
        picked = {k: v for k, v in raw.items() if k in self.defaults}
        if not picked:
            return []
        self.set(**picked)
        self.save()
        log.info("首次运行，已按模板 %s 初始化 %d 项", p.name, len(picked))
        return sorted(picked)

    def seed_from(self, path, keys: list[str] | None = None) -> list[str]:
        """第一次运行时，从旧版配置文件把同名项抄过来。

        只在**还没有自己的配置文件**时动手，所以不会覆盖用户后来的修改。
        迁移一个老项目时这一步很关键：不然界面打开全是默认值，用户以为设置丢了。
        """
        if not self.fresh:
            return []
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(raw, dict):
            return []
        picked = {k: v for k, v in raw.items()
                  if k in self.defaults and (not keys or k in keys)}
        changed = self.set(**picked)
        if picked:
            self.save()
            log.info("已从旧配置导入 %d 项：%s", len(picked), "、".join(sorted(picked)))
        return changed

    # ---------- 界面值 -> 配置 ----------
    def absorb(self, params: dict, keys: list[str] | None = None) -> list[str]:
        """把表单当前值并进配置并落盘。返回真正变了的项（用于写日志）。"""
        picked = {k: params[k] for k in (keys or params) if k in self.defaults and k in params}
        changed = self.update_from_dict(picked)
        if changed:
            self.save()
            self.studio.apply_env()
            log.info("界面上未保存的改动已生效：%s", "、".join(changed))
        return changed

    # ---------- 类型 ----------
    def _coerce(self, key: str, value):
        default = self.defaults.get(key)
        if isinstance(default, bool):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on", "是")
            return bool(value)
        if isinstance(default, int) and not isinstance(default, bool):
            try:
                num = int(float(value))
            except (TypeError, ValueError):
                return default
            lo, hi = self.bounds.get(key, (None, None))
            if lo is not None:
                num = max(lo, num)
            if hi is not None:
                num = min(hi, num)
            return num
        if isinstance(default, float):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default
        if isinstance(default, str):
            return "" if value is None else str(value)
        return value

    def as_dict(self) -> dict:
        return dict(self.data)
