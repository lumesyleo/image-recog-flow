"""Velluwork：给没带界面的命令行工具套一个本地工作台。

不是一个 Web 框架，也不是一个 UI 库，而是把「一个本地小工具总要做的那几件事」
拆成可选的组件：

    Studio        核心：路径、配置、任务、面板、HTTP 服务
    mirrors       镜像通道（pypi / npm / hf / torch / github）
    pkg           包管理器适配（uv / pip / npm / pnpm）
    updates       依赖更新检查（索引版本 + git 提交）
    downloads     可续传下载
    assets        远程资源集（模型权重这类）
    envcheck      环境自检（不 import 重库）
    files         文件扫描、格式化、打开
    net           调 HTTP 服务（可取消的 POST、探活、鉴权头）
    llm           多接口模型调用（OpenAI / Anthropic / Gemini）
    models        模型清单（探测 + 手填、命名、选中、试跑）
    proc          子进程（短命令 / 常驻服务）
    cli           一条命令行 → 表单字段 + 任务（模板、占位符、进度解析）
    jobs          任务中心（单任务、软取消、强制停止）

前端是 web/ 下的一份原生 HTML/CSS/JS，不需要构建，也不认识业务。
"""

from __future__ import annotations

__version__ = "0.6.3"

from .app import Studio
from .config import Settings
from .paths import Paths

# 组件以模块形式导出，按需 import；这里导出是为了 IDE 能提示 velluwork.envcheck 之类
from . import (  # noqa: E402
    assets,
    cli,
    config,
    download,
    envcheck,
    files,
    jobs,
    llm,
    log,
    mirrors,
    models,
    net,
    panels,
    pkg,
    proc,
    updates,
    view,
)

__all__ = [
    "Studio",
    "Settings",
    "Paths",
    "assets",
    "cli",
    "config",
    "download",
    "envcheck",
    "files",
    "jobs",
    "llm",
    "log",
    "mirrors",
    "models",
    "net",
    "panels",
    "pkg",
    "proc",
    "updates",
    "view",
]
