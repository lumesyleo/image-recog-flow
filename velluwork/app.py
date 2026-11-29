"""Studio：把路径、配置、任务、镜像、面板装在一起的那个对象。

一个进程一个 Studio。所有组件都挂在它上面，不搞模块级单例——原项目用全局单例，
测试时两个用例互相污染（一个把源改成南京，另一个还在等上海）。这里要清理就新建一个。

最小用法（完整可跑的例子见 examples/）：

    st = Studio(name="我的工具", subtitle="把 A 变成 B", icon="bi-box-seam")
    st.checks("checks").add("python", "Python", envcheck.check_python)
    st.progress("progress")
    st.results("results", title="产物")

    @st.job("run", title="处理")
    def _run(emit, cancel, params):
        emit("log", "开始")
        ...
        emit("result", {"name": "结果", "meta": [{"text": "完成"}]})

    st.run_from_cli()
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.parse
from pathlib import Path

from . import files, log as logmod, server
from .config import Settings
from .download import Downloads
from .jobs import Jobs
from .mirrors import Mirrors
from .panels import (ChecksPanel, ConsolePanel, FormPanel, HtmlPanel, ListPanel,
                     NoticePanel, ProgressPanel, ResultsPanel)
from .paths import Paths
from .pkg import Packages
from .proc import Procs
from .view import View

DEFAULT_SETTINGS = {
    "host": "127.0.0.1",
    "port": 8090,
    "open_browser": True,
    "max_upload_mb": 512,
    "pkg_timeout": 60,
    "pkg_retries": 5,
    "hf_timeout": 30,
    "hf_retries": 3,
}

BOUNDS = {
    "port": (1024, 65535),
    "max_upload_mb": (1, 65536),
    "pkg_timeout": (5, 3600),
    "pkg_retries": (1, 50),
    "hf_timeout": (5, 600),
    "hf_retries": (1, 20),
}


class Studio:
    def __init__(self, name: str, subtitle: str = "", icon: str = "bi-grid-1x2",
                 version: str = "", root: str | os.PathLike | None = None,
                 web_root: str | os.PathLike | None = None,
                 settings: dict | None = None, bounds: dict | None = None,
                 channels: list | None = None, verbose: bool = False,
                 settings_file: str = "app_settings.json",
                 settings_template: str | None = None,
                 mirror_store=None) -> None:
        self.verbose = verbose
        self.paths = Paths(root)
        self.app = {
            "name": name,
            "subtitle": subtitle,
            "icon": icon,
            "version": version,
            "badges": [],
        }
        self.view = View(self.app)
        # 日志 handler 要在这里就装上：配置阶段（按模板初始化、从旧配置迁移）本身
        # 就会写日志，等到 run() 再 setup，那几行会掉进「handler 还没挂」的空档里——
        # 排查时看着像「模板没生效」，其实只是没记下来。run() 里再调一次是幂等的。
        logmod.setup(self.paths.logs, verbose=self.verbose, name=self._log_name())
        self._actions: dict = {}
        self._jobs: dict = {}
        self._finish_hooks: list = []
        self._env_hooks: list = []
        self._results_panels: list = []
        self.env_vars: dict = {}
        self.url = ""

        merged = dict(DEFAULT_SETTINGS)
        merged.update(settings or {})
        # settings_file 单独可配：宿主自己也可能有一个 app_settings.json（项目原有配置），
        # 两边写同一个文件会互相把对方的字段洗掉。
        # settings_template 指向仓库里的 *.example.json：首次运行按它生成 settings_file，
        # 前者入库、后者被 .gitignore 忽略，机器路径就不会混进版本库。
        self.settings = Settings(self, merged, bounds={**BOUNDS, **(bounds or {})},
                                 filename=settings_file, template=settings_template)
        self.proc = Procs()
        self.jobs = Jobs(self)
        self.mirrors = Mirrors(self, channels, store=mirror_store)
        self.packages = Packages(self)
        self.downloads = Downloads(self)
        self.web_root = self._find_web(web_root)

        # 通用动作：界面上任何 path 字段都能直接调用
        self.action("open_path", self._act_open_path)

    # ---------------------------------------------------------------- 基础设施
    @staticmethod
    def _find_web(explicit) -> Path:
        here = Path(__file__).resolve().parent
        cands: list[Path] = []
        if explicit:
            cands.append(Path(explicit))
        if os.environ.get("VELLUWORK_WEB"):
            cands.append(Path(os.environ["VELLUWORK_WEB"]))
        # 包内 -> 上一级 -> 再上一级（仓库布局 velluwork-kit/web），最后兜底当前目录
        cands.append(here / "web")
        cands.extend(p / "web" for p in here.parents[:3])
        cands.append(Path.cwd() / "web")
        for c in cands:
            if (c / "index.html").is_file():
                return c.resolve()
        raise FileNotFoundError(
            "找不到前端资源 web/。把 velluwork-kit/web 放到项目里，或用 VELLUWORK_WEB 指向它。"
        )

    def action(self, aid: str, fn) -> None:
        """注册同步动作。fn(params) -> dict | str | None。必须快——超过 200ms 就该做成任务。"""
        self._actions[aid] = fn

    def job(self, jid: str, title: str | None = None, hard=None):
        """注册任务。被装饰的函数签名是 fn(emit, cancel, params)。"""
        def deco(fn):
            self._jobs[jid] = {"title": title or jid, "fn": fn, "hard": hard}
            return fn
        return deco

    def on_finish(self, fn):
        """任务结束（无论成败）后回调，用来刷新自检、资产这类派生面板。可当装饰器用。"""
        self._finish_hooks.append(fn)
        return fn

    def env_hook(self, fn):
        """apply_env 时额外注入环境变量。fn(studio)。可当装饰器用。"""
        self._env_hooks.append(fn)
        return fn

    def set_env(self, **kw) -> None:
        self.env_vars.update(kw)
        self.apply_env()

    def apply_env(self) -> None:
        """把配置落到进程环境。子进程（pip/uv/npm）会继承。"""
        for k, v in self.env_vars.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)
        try:
            self.mirrors.apply_env(os.environ)
        except Exception:
            logmod.get("app").debug("镜像环境变量注入失败", exc_info=True)
        for fn in self._env_hooks:
            try:
                fn(self)
            except Exception:
                logmod.get("app").debug("环境变量钩子失败", exc_info=True)

    def result(self, item: dict) -> None:
        """往第一个结果面板追加一张卡。任务里 emit("result", …) 最终走到这里。"""
        if self._results_panels:
            self._results_panels[0].add(item)

    @staticmethod
    def file_url(path) -> str:
        """结果卡片里的下载链接。空格、中文、Windows 反斜杠都要转义，别手拼字符串。"""
        return "/api/file?path=" + urllib.parse.quote(str(path))

    def set_url(self, url: str) -> None:
        self.url = url

    # ---------------------------------------------------------------- 面板
    def checks(self, pid: str = "checks", title: str = "环境自检", col: str = "left"):
        """返回 envcheck.Checks：既是一块面板，也是检查项注册表。"""
        from .envcheck import Checks
        return Checks(self, title=title, col=col, pid=pid)

    def form(self, pid: str, title: str = "", fields: list | None = None,
             submit: dict | None = None, buttons: list | None = None,
             col: str = "main", hint: str = "") -> FormPanel:
        p = FormPanel(self, pid, title=title, fields=fields, submit=submit,
                      buttons=buttons, col=col, hint=hint)
        self.view.add_panel(p)
        return p

    def list(self, pid: str, title: str = "", items: list | None = None,
             actions: list | None = None, col: str = "left", empty: str = "暂无内容",
             hint: str = "") -> ListPanel:
        p = ListPanel(self, pid, title=title, items=items, actions=actions,
                      col=col, empty=empty, hint=hint)
        self.view.add_panel(p)
        return p

    def progress(self, pid: str = "progress", title: str = "", col: str = "main",
                 overall_label: str = "总进度", current_label: str = "当前任务") -> ProgressPanel:
        p = ProgressPanel(self, pid, title=title, col=col,
                          overall_label=overall_label, current_label=current_label)
        self.view.add_panel(p)
        return p

    def results(self, pid: str = "results", title: str = "结果", col: str = "main",
                empty: str = "尚无结果") -> ResultsPanel:
        p = ResultsPanel(self, pid, title=title, col=col, empty=empty)
        self.view.add_panel(p)
        self._results_panels.append(p)
        return p

    def notice(self, pid: str = "notice", title: str = "", text: str = "",
               tone: str = "accent", icon: str = "bi-info-circle",
               actions: list | None = None, col: str = "full-top",
               visible: bool = True) -> NoticePanel:
        p = NoticePanel(self, pid, title=title, text=text, tone=tone, icon=icon,
                        actions=actions, col=col, visible=visible)
        self.view.add_panel(p)
        return p

    def html(self, pid: str, html: str = "", title: str = "", col: str = "main",
             card: bool = True) -> HtmlPanel:
        p = HtmlPanel(self, pid, html=html, card=card, title=title, col=col)
        self.view.add_panel(p)
        return p

    def console(self, pid: str = "console", title: str = "终端", col: str = "full",
                prompt: str = ">", cwd=None, placeholder: str = "输入命令，回车执行",
                hint: str = "") -> ConsolePanel:
        """终端面板：可编辑的命令行 + 输出。一个应用一个，重复调用返回同一个。

        给「本来就是一个命令行工具」的项目用：宿主把参数拼成命令塞进 `set_command()`，
        用户点开能改、能补参数、能手动敲 `pip list` 查状态，输出原样回来。
        命令也走任务中心（单任务），所以跑长命令时进度条那边同样显示在跑。
        """
        existing = self.view.console
        if existing is not None:
            return existing
        p = ConsolePanel(self, pid, title=title, col=col, prompt=prompt, cwd=cwd,
                         placeholder=placeholder, hint=hint)
        self.view.add_panel(p)
        self.view.add_console(p)
        return p

    # ---------------------------------------------------------------- 协议入口
    def state(self, since_v: int = -1, since_log: int = 0, since_c: int = 0) -> dict:
        v = self.view
        reset = since_v > v.rev or since_log > v.log_seq
        need_view = reset or since_v != v.rev
        return {
            "v": v.rev,
            "reset": reset,
            "view": v.snapshot() if need_view else None,
            "log": v.log_since(since_log),
            # 终端单独一条通道：独立游标、独立 reset，和面板树互不影响
            "console": v.console_since(since_c),
            "toasts": v.take_toasts(),
        }

    def run_request(self, body: dict) -> dict:
        kind = (body.get("kind") or "act").lower()
        rid = body.get("id") or ""
        params = body.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if kind == "job":
            spec = self._jobs.get(rid)
            if spec is None:
                return {"error": f"未注册的任务：{rid}"}
            if self.jobs.running() is not None:
                return {"error": "已有任务在运行，先等它结束或停止"}
            title = spec["title"]
            fn = spec["fn"]
            # 界面上的当前值先并进配置：避免「改了没保存」，界面显示 A、任务读到 B
            self.settings.absorb(params)

            def wrapped(emit, cancel):
                return fn(emit, cancel, params)

            job = self.jobs.start(rid, title, wrapped, meta={"params": params})
            if job is None:
                return {"error": "启动失败：已有任务在运行"}
            return {"ok": True, "job": job.id}

        if kind == "console":
            con = self.view.console
            if con is None:
                return {"error": "没有终端面板"}
            command = str((params or {}).get("command") or "").strip()
            if not command:
                return {"error": "命令为空"}
            if self.jobs.running() is not None:
                return {"error": "已有任务在运行，先等它结束或停止"}

            def wrapped(emit, cancel):
                return con.execute(command, emit, cancel)

            job = self.jobs.start("console", command[:60], wrapped, meta={"command": command})
            if job is None:
                return {"error": "启动失败：已有任务在运行"}
            return {"ok": True, "job": job.id}

        fn = self._actions.get(rid)
        if fn is None:
            return {"error": f"未注册的动作：{rid}"}
        try:
            res = fn(params)
        except Exception as exc:  # noqa: BLE001
            logmod.get("app").exception("动作失败：%s", rid)
            return {"error": f"{type(exc).__name__}：{exc}"}
        if res is None:
            return {"ok": True}
        if isinstance(res, str):
            return {"ok": True, "toast": res}
        return {"ok": True, **res}

    def _act_open_path(self, params: dict) -> dict:
        raw = (params or {}).get("path") or self.paths.root
        try:
            files.open_path(raw)
            return {"toast": {"text": "已在文件管理器中打开", "tone": "ok"}}
        except Exception as exc:  # noqa: BLE001
            return {"error": f"打不开：{exc}"}

    def _log_name(self) -> str:
        """日志文件名用应用名，去掉空格——「批量图片 AI 识别」→ 批量图片-ai-识别。"""
        return self.app.get("name", "studio").replace(" ", "-").lower()

    # ---------------------------------------------------------------- 启动
    def run(self, host: str | None = None, port: int | None = None,
            open_browser: bool | None = None) -> int:
        logmod.setup(self.paths.logs, verbose=self.verbose, name=self._log_name())
        self.apply_env()
        self.settings.save()
        log = logmod.get("app")
        log.info("%s 启动", self.app.get("name"))
        log.info("  工作目录 %s", self.paths.root)
        log.info("  前端资源 %s", self.web_root)
        log.info("  解释器 %s", sys.executable)
        if logmod.log_file():
            log.info("  日志文件 %s", logmod.log_file())
        return server.serve(
            self,
            host=host or self.settings.get("host", "127.0.0.1"),
            port=int(port or self.settings.get("port", 8090)),
            open_browser=self.settings.get("open_browser", True) if open_browser is None else open_browser,
        )

    def run_from_cli(self, argv: list[str] | None = None) -> int:
        ap = argparse.ArgumentParser(prog=self.app.get("name") or "studio")
        ap.add_argument("--host", default=None)
        ap.add_argument("--port", type=int, default=None)
        ap.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
        ap.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
        ap.add_argument("--web", default=None, help="前端资源目录（默认自动查找 web/）")
        args = ap.parse_args(argv)
        if args.verbose:
            self.verbose = True
        if args.web:
            self.web_root = Path(args.web).resolve()
        return self.run(host=args.host, port=args.port,
                        open_browser=False if args.no_browser else None)
