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

# 保存设置的动作 id。框架自己注册，宿主不用管——
# 「每页一个保存」和「顶栏一个全局保存」都走它。
SAVE_ACTION = "settings:save"


def save_button(scope: str = "page", label: str = "保存设置",
                action: str | None = None) -> dict:
    """保存按钮的 spec。

    `save: True` 是给前端看的标记：它知道这颗按钮存完之后要把对应的
    「未保存」标记清掉。`scope` 说明存多大范围——"page" 只存这块表单，
    "all" 把所有表单一起存。前端据此决定发来多少字段。

    `action` 默认走框架的 `settings:save`；宿主的设置若存在自己的文件里
    （比如项目原有的配置），可以把顶栏和每页保存一起指到自定义动作。
    """
    return {"id": action or SAVE_ACTION, "label": label, "icon": "bi-check2",
            "style": "outline sm", "save": True, "scope": scope,
            "params": {"scope": scope}}


class Studio:
    def __init__(self, name: str, subtitle: str = "", icon: str = "bi-grid-1x2",
                 version: str = "", root: str | os.PathLike | None = None,
                 web_root: str | os.PathLike | None = None,
                 settings: dict | None = None, bounds: dict | None = None,
                 channels: list | None = None, verbose: bool = False,
                 settings_file: str = "app_settings.json",
                 settings_template: str | None = None,
                 mirror_store=None, pages: list | None = None,
                 global_save: bool = False, save_label: str = "保存全部设置",
                 save_action: str | None = None) -> None:
        self.verbose = verbose
        # 顶栏和每页保存共用的动作 id。宿主的设置若存在自己的文件里，
        # 传进来指到自己的保存动作；默认还是框架的 settings:save。
        self.save_action = save_action or SAVE_ACTION
        self.paths = Paths(root)
        self.app = {
            "name": name,
            "subtitle": subtitle,
            "icon": icon,
            "version": version,
            "badges": [],
        }
        # 顶栏的全局保存：设置项拆到好几页以后，「保存」不能只长在某一页上。
        # 有了它，用户在任何一页都能把全部设置存下来；每页再各自带一颗
        # 「保存本页设置」（form(save=True) 生成），存哪页算哪页。
        if global_save:
            self.app["save"] = {"id": self.save_action, "label": save_label, "icon": "bi-check2"}
        self.view = View(self.app)
        # 导航：界面左侧那一列入口，每一项对应右侧一块内容。
        # 给「设置」这类改一次就能长期用的内容用——它们平时该收起来，
        # 而不是跟每天都要看的东西挤在一列里。
        # 每项 {"id","label","icon","group","disabled"}；不传就没有导航，行为跟以前一样。
        # panel 的 page= 指定归属；"*" 表示横跨所有页（横幅）。
        self.pages = [dict(p) for p in (pages or [])]
        self.view.pages = self.pages
        # 日志 handler 要在这里就装上：配置阶段（按模板初始化、从旧配置迁移）本身
        # 就会写日志，等到 run() 再 setup，那几行会掉进「handler 还没挂」的空档里——
        # 排查时看着像「模板没生效」，其实只是没记下来。run() 里再调一次是幂等的。
        logmod.setup(self.paths.logs, verbose=self.verbose, name=self._log_name())
        self._actions: dict = {}
        self._jobs: dict = {}
        self._finish_hooks: list = []
        self._env_hooks: list = []
        self._save_hooks: list = []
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
        self.action("browse_path", self._act_browse_path)
        self.action("make_dir", self._act_make_dir)
        self.action("remove_dir", self._act_remove_dir)
        # 保存设置：每页那颗和顶栏那颗都是它
        self.action(SAVE_ACTION, self._act_save_settings)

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

    def on_save(self, fn):
        """保存设置之后的回调。fn(changed: list[str], scope: str) -> dict | None。

        设置存下去之后，宿主常有几件事要做：刷新折叠行的摘要、把新输出目录
        加进允许访问的路径、重新探一次接口。返回值可以带 {"toast": ...}
        把提示语换成宿主自己的说法。
        """
        self._save_hooks.append(fn)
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
    def checks(self, pid: str = "checks", title: str = "环境自检", col: str = "left",
               page: str = ""):
        """返回 envcheck.Checks：既是一块面板，也是检查项注册表。"""
        from .envcheck import Checks
        return Checks(self, title=title, col=col, pid=pid, page=page)

    def form(self, pid: str, title: str = "", fields: list | None = None,
             submit: dict | None = None, buttons: list | None = None,
             col: str = "main", hint: str = "", page: str = "",
             save: bool | str = False) -> FormPanel:
        """一块表单。save=True 时自动加一颗「保存设置」，只存这一块表单的字段。

        设置拆成好几页以后，每页都得能存自己的东西——否则用户在「提示词」页
        改完，得跑到「目录与输出」页去点那颗只此一颗的保存键。
        """
        buttons = list(buttons or [])
        if save:
            label = save if isinstance(save, str) else "保存设置"
            buttons.insert(0, save_button("page", label, self.save_action))
        p = FormPanel(self, pid, title=title, fields=fields, submit=submit,
                      buttons=buttons, col=col, hint=hint, page=page)
        if save:
            # 标成「设置表」：前端据此决定它算不算未保存、要不要进全局保存。
            # 临时表单（补录模型那种）不标，免得顶栏的保存按钮被无关改动点亮。
            p.data["settings"] = True
        self.view.add_panel(p)
        return p

    def list(self, pid: str, title: str = "", items: list | None = None,
             actions: list | None = None, col: str = "left", empty: str = "暂无内容",
             hint: str = "", page: str = "") -> ListPanel:
        p = ListPanel(self, pid, title=title, items=items, actions=actions,
                      col=col, empty=empty, hint=hint, page=page)
        self.view.add_panel(p)
        return p

    def progress(self, pid: str = "progress", title: str = "", col: str = "main",
                 overall_label: str = "总进度", current_label: str = "当前任务",
                 page: str = "") -> ProgressPanel:
        p = ProgressPanel(self, pid, title=title, col=col,
                          overall_label=overall_label, current_label=current_label,
                          page=page)
        self.view.add_panel(p)
        return p

    def results(self, pid: str = "results", title: str = "结果", col: str = "main",
                empty: str = "尚无结果", page: str = "") -> ResultsPanel:
        p = ResultsPanel(self, pid, title=title, col=col, empty=empty, page=page)
        self.view.add_panel(p)
        self._results_panels.append(p)
        return p

    def notice(self, pid: str = "notice", title: str = "", text: str = "",
               tone: str = "accent", icon: str = "bi-info-circle",
               actions: list | None = None, col: str = "full-top",
               visible: bool = True, page: str = "") -> NoticePanel:
        p = NoticePanel(self, pid, title=title, text=text, tone=tone, icon=icon,
                        actions=actions, col=col, visible=visible, page=page)
        self.view.add_panel(p)
        return p

    def html(self, pid: str, html: str = "", title: str = "", col: str = "main",
             card: bool = True, page: str = "") -> HtmlPanel:
        p = HtmlPanel(self, pid, html=html, card=card, title=title, col=col, page=page)
        self.view.add_panel(p)
        return p

    def console(self, pid: str = "console", title: str = "终端", col: str = "full",
                prompt: str = ">", cwd=None, placeholder: str = "输入命令，回车执行",
                hint: str = "", page: str = "") -> ConsolePanel:
        """终端面板：可编辑的命令行 + 输出。一个应用一个，重复调用返回同一个。

        给「本来就是一个命令行工具」的项目用：宿主把参数拼成命令塞进 `set_command()`，
        用户点开能改、能补参数、能手动敲 `pip list` 查状态，输出原样回来。
        命令也走任务中心（单任务），所以跑长命令时进度条那边同样显示在跑。
        """
        existing = self.view.console
        if existing is not None:
            return existing
        p = ConsolePanel(self, pid, title=title, col=col, prompt=prompt, cwd=cwd,
                         placeholder=placeholder, hint=hint, page=page)
        self.view.add_panel(p)
        self.view.add_console(p)
        return p

    # ---------------------------------------------------------------- 作业控制条
    def jobbar(self, start: dict | None = None, page: str = "", hint: str = "") -> dict:
        """作业控制条：开始 / 停止 / 强制停止。放在某一页顶部（默认第一页）。

        「开始」是这条控制条唯一需要宿主指定的东西：跑哪个任务、跨哪些面板取值
        （from，和表单里的按钮一个写法）。停止和强制停止走任务中心的两个接口，
        状态（跑没跑、跑了多久、多久之前开始）也只有任务中心知道，所以这两颗按钮
        由框架画，宿主不用管。
        """
        spec = {"page": page, "hint": hint, "start": dict(start or {})}
        self.view.jobbar = spec
        self.view.bump()
        return spec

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
            # 兜底：id 实际是个作业（面板 actions 没写 kind:"job"，或旧宿主没迁移）。
            # 按 job 启动，语义和 kind="job" 一致——作业本来就要独占运行。
            if rid in self._jobs:
                return self.run_request({"kind": "job", "id": rid, "params": params})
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

    def _act_save_settings(self, params: dict) -> dict:
        """保存设置：把界面上发来的值并进配置并落盘。

        存多大范围由前端决定（它决定发多少字段过来）：每页那颗按钮只发
        本页表单的字段，顶栏那颗把所有表单的字段一起发来。这里只管把
        属于设置的项写下去——不认识的键（表单里的临时字段）自动忽略。
        """
        p = dict(params or {})
        scope = str(p.pop("scope", "page") or "page")
        changed = self.settings.absorb(p)
        # 存完把面板里的声明值对齐到刚落盘的值。
        # 不对齐的话：面板的字段值是建面板那一刻的快照，用户存过的新值没写回去；
        # 等面板因为结构变化重建，输入框会拿旧值当种子——看着像"保存没生效"。
        self._sync_setting_fields(p)
        extra: dict = {}
        for fn in self._save_hooks:
            try:
                res = fn(changed, scope)
                if isinstance(res, dict):
                    extra.update(res)
            except Exception:  # noqa: BLE001
                logmod.get("app").exception("保存后的回调失败")
        if extra.get("toast"):
            return {"toast": extra["toast"]}
        if not changed:
            return {"toast": {"text": "没有需要保存的改动", "tone": ""}}
        word = "全部设置" if scope == "all" else "本页设置"
        shown = "、".join(changed[:3]) + ("…" if len(changed) > 3 else "")
        return {"toast": {"text": f"已保存{word} {len(changed)} 项：{shown}", "tone": "ok"}}

    def _sync_setting_fields(self, params: dict) -> None:
        """把刚存下的值写回各表单面板的字段声明。

        只改**这次存过的那几个键**——别的字段用户可能正在改、还没存，
        把它按旧值盖回去等于替用户做决定。
        """
        keys = [k for k in params if k in self.settings.defaults]
        if not keys:
            return
        for panel in self.view.panels():
            if getattr(panel, "type", "") != "form":
                continue
            touched = False
            for f in panel.data.get("fields", []) or []:
                k = f.get("key")
                if k in keys:
                    f["value"] = self.settings.get(k)
                    touched = True
                # 镜像字段：开关是另一个键（<key>_on），存的是开关那个键的值。
                # 开关状态也要跟着更新，否则面板上那个开关停在旧位置。
                sw = f.get("switch_key")
                if sw and sw in keys:
                    f["enabled"] = bool(self.settings.get(sw))
                    touched = True
            if touched:
                panel.bump()

    def _act_open_path(self, params: dict) -> dict:
        raw = (params or {}).get("path") or self.paths.root
        try:
            files.open_path(raw)
            return {"toast": {"text": "已在文件管理器中打开", "tone": "ok"}}
        except Exception as exc:  # noqa: BLE001
            return {"error": f"打不开：{exc}"}

    def _act_browse_path(self, params: dict) -> dict:
        """给「选择文件夹」按钮列一层目录。

        不限制在 root 内——挑输出目录常常在项目外（移动硬盘、D:/输出），
        跟 `open_path` 一个道理。读是只读的；但同一层里还给出
        「当前目录能不能删」的判断，护栏在 files.removable 里。
        """
        p = params or {}
        try:
            return {"browse": files.browse(
                p.get("path") or self.paths.root,
                folders_only=bool(p.get("folders_only", True)),
                protect=(self.paths.root,),
            )}
        except Exception as exc:  # noqa: BLE001
            return {"error": f"读不到这个目录：{exc}"}

    def _act_make_dir(self, params: dict) -> dict:
        """在给定目录下新建一个子目录。名字只能是名字，校验在 files.make_dir。"""
        p = params or {}
        try:
            path = files.make_dir(p.get("parent") or self.paths.root, p.get("name") or "")
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}
        logmod.get("app").info("新建目录 %s", path)
        return {"path": path, "toast": {"text": "已新建目录", "tone": "ok"}}

    def _act_remove_dir(self, params: dict) -> dict:
        """删目录。非空目录必须显式 recursive；护栏在 files.removable。

        `dry_run` 只报情况不删——界面先问一句「这目录里有几项」，用户点了才算数。
        """
        p = params or {}
        try:
            res = files.remove_dir(p.get("path") or "",
                                   recursive=bool(p.get("recursive")),
                                   dry_run=bool(p.get("dry_run")),
                                   protect=(self.paths.root,))
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}
        if res.get("error"):
            return res
        if p.get("dry_run"):
            return res
        logmod.get("app").warning("删除目录 %s（%s 项）", res.get("removed"), res.get("items"))
        res["toast"] = {"text": "目录已删除", "tone": "ok"}
        return res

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
