"""资源集：把「一堆该落在项目目录里的远程文件」管起来。

典型的例子是 Hugging Face 上的模型权重：四五个仓库、每个仓库两三个文件、
总共一两百 MB。直接用 hub 的全局缓存会有三个问题——
  1. 换个项目就重复下一遍；
  2. 想清理不知道删哪儿；
  3. 缓存路径不由你决定，拷到另一台机器就找不到了。

所以这里的原则是：**权重落在项目下的 models/<repo>/，按普通文件存放**，
下载走自己的可续传通道，另提供「从本机已有缓存导入」兜底。

只读 Hugging Face 的公开 REST API（/api/models/<repo>），不依赖 huggingface_hub，
这样 Python 和 Node 两侧可以共用同一份逻辑。
"""

from __future__ import annotations

import json
import shutil
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .download import Task
from .files import human_size
from .log import get
from .panels import ListPanel

log = get("assets")

UA = "velluwork-kit/assets"
AUX_DIRS = {"figures", "docs", "images", "assets", ".github"}
AUX_EXT = (".md", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")


@dataclass
class Repo:
    key: str
    repo: str
    label: str
    files: tuple[str, ...] = ("config.json", "model.safetensors")
    params: str = ""

    @property
    def dirname(self) -> str:
        return self.repo.split("/")[-1]


def _is_aux(name: str) -> bool:
    low = name.lower()
    if low in (".gitattributes", ".gitignore"):
        return True
    if low.split("/", 1)[0] in AUX_DIRS:
        return True
    return low.endswith(AUX_EXT)


def _list_files(endpoint: str, repo: str, timeout: float = 20.0) -> list[tuple[str, int | None]]:
    """读仓库文件清单。优先带 blobs 拿到体积，拿不到就退化成「体积未知」。"""
    base = endpoint.rstrip("/")
    for suffix in ("?blobs=true", ""):
        url = f"{base}/api/models/{repo}{suffix}"
        try:
            req = urllib.request.Request(url)
            req.add_header("User-Agent", UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            out = []
            for s in data.get("siblings") or []:
                name = s.get("rfilename")
                if not name:
                    continue
                size = s.get("size")
                if size is None and isinstance(s.get("lfs"), dict):
                    size = s["lfs"].get("size")
                out.append((name, int(size) if isinstance(size, int) else None))
            if out:
                return out
        except Exception as exc:  # noqa: BLE001
            log.debug("列出 %s 失败（%s）：%s", repo, suffix or "无参数", exc)
    return []


class HFAssets:
    def __init__(self, studio, repos: list[Repo], title: str = "模型权重",
                 land: str = "models", channel: str = "hf", pid: str = "assets",
                 col: str = "left") -> None:
        self.studio = studio
        self.repos = repos
        self.title = title
        self.land = land
        self.channel = channel
        self.panel = ListPanel(studio, pid, title=title, col=col, empty="尚未扫描")
        studio.view.add_panel(self.panel)
        self._pid = pid
        self.panel.data["actions"] = [
            {"id": f"{pid}:download", "label": "下载 / 补齐", "icon": "bi-cloud-arrow-down",
             "style": "outline", "needs_idle": True},
            {"id": f"{pid}:import", "label": "从本地缓存导入", "icon": "bi-box-arrow-in-down",
             "style": "ghost", "needs_idle": True},
        ]
        studio.action(f"{pid}:download", self._action_download)
        studio.action(f"{pid}:import", self._action_import)

    # ---------- 位置 ----------
    def root(self) -> Path:
        base = self.studio.paths.root / self.land
        base.mkdir(parents=True, exist_ok=True)
        return base

    def repo_dir(self, r: Repo) -> Path:
        return self.root() / r.dirname

    def endpoint(self) -> str:
        return self.studio.mirrors.value(self.channel)

    # ---------- 扫描 ----------
    def scan(self) -> list[dict]:
        rows = []
        ready = 0
        total = 0
        for r in self.repos:
            d = self.repo_dir(r)
            missing = [f for f in r.files if not (d / f).is_file()]
            size = 0
            if d.is_dir():
                for p in d.rglob("*"):
                    if p.is_file() and ".cache" not in p.parts:
                        size += p.stat().st_size
            total += size
            ok = not missing
            ready += 1 if ok else 0
            rows.append({
                "label": r.label,
                "tag": r.params,
                "status": "ok" if ok else "fail",
                "detail": (f"{len(r.files)}/{len(r.files)} 个文件" if ok
                           else f"缺 {', '.join(missing)} · 目录 {d.name}"),
                "value": human_size(size) if size else "—",
                "_ok": ok,
                "_size": size,
            })
        self.panel.set_items(rows)
        self.panel.note = f"{ready}/{len(self.repos)} · {human_size(total)}"
        self.panel.bump()
        return rows

    # ---------- 下载 ----------
    def download(self, emit, cancel=None) -> bool:
        endpoint = self.endpoint()
        emit("log", f"下载源：{endpoint} · 落地目录 {self.root()}")
        plan: list[Task] = []
        for r in self.repos:
            files = _list_files(endpoint, r.repo)
            if not files:
                emit("log", f"[失败] 无法列出 {r.repo} 的文件清单。可换个下载源，或用「从本地缓存导入」。")
                return False
            picked = [(n, s) for n, s in files if not n.startswith(".") and not _is_aux(n)]
            known = sum(s or 0 for _, s in picked)
            emit("log", f"→ {r.label}  {r.repo}  {len(picked)} 个文件"
                        + (f" · {human_size(known)}" if known else ""))
            for name, size in picked:
                url = f"{endpoint.rstrip('/')}/{r.repo}/resolve/main/{urllib.parse.quote(name, safe='/')}"
                plan.append(Task(url=url, dest=self.repo_dir(r) / name, label=name,
                                 size=size, key=f"{r.repo}/{name}"))

        if not plan:
            emit("log", "[失败] 没有可下载的文件")
            return False

        pending = []
        for t in plan:
            if t.dest.is_file():
                actual = t.dest.stat().st_size
                if t.size is None or actual == t.size:
                    continue
            pending.append(t)
        have = len(plan) - len(pending)
        emit("log", f"共 {len(plan)} 个文件；已有 {have} 个，待下 {len(pending)} 个")
        if not pending:
            emit("progress", {"overall": 1.0, "overall_text": "已全部就绪",
                              "current": 1.0, "current_text": "无需下载"})
            self.scan()
            return True

        left = self.studio.downloads.partial_bytes()
        if left:
            emit("log", f"发现 {human_size(left)} 未下完的分片，接着上次的位置继续。")

        ok = self.studio.downloads.fetch_many(
            pending, emit=lambda d: emit("progress", d), cancel=cancel,
            title="下载资源",
        )
        self.scan()
        if not ok:
            emit("log", "下载未完成。断点已保留，再点一次会从断开处继续。")
            return False
        emit("log", "✓ 全部文件已落盘")
        return True

    # ---------- 从缓存导入 ----------
    def candidate_caches(self) -> list[Path]:
        out = []
        env = __import__("os").environ.get("HF_HUB_CACHE")
        if env:
            out.append(Path(env))
        home = Path.home()
        out += [home / ".cache" / "huggingface" / "hub",
                home / ".cache" / "huggingface",
                self.root() / ".hf-cache"]
        seen, uniq = set(), []
        for p in out:
            if p not in seen and p.exists():
                seen.add(p)
                uniq.append(p)
        return uniq

    def _snapshots(self) -> dict[str, Path]:
        """直接读缓存目录结构，不调 hub 的 local_files_only。

        `models--org--name/snapshots/<rev>/` 是固定布局，扫一遍比让 hub 判断
        「缓存里到底有没有」更确定——它在 local_dir 与离线模式组合时会误报。
        """
        found: dict[str, Path] = {}
        for cache in self.candidate_caches():
            for d in cache.glob("models--*"):
                if not d.is_dir():
                    continue
                parts = d.name.split("--")
                if len(parts) < 3:
                    continue
                repo = f"{parts[1]}/{'--'.join(parts[2:])}"
                snaps = sorted((d / "snapshots").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
                if snaps:
                    found.setdefault(repo, snaps[0])
        return found

    def import_cache(self, emit, cancel=None) -> bool:
        caches = self.candidate_caches()
        if not caches:
            emit("log", "没有找到 Hugging Face 缓存目录，请改用在线下载。")
            return False
        emit("log", "搜索缓存：" + " · ".join(str(c) for c in caches))
        snaps = self._snapshots()
        ok_all = True
        for i, r in enumerate(self.repos, start=1):
            if cancel is not None and cancel.is_set():
                return False
            emit("stage", (f"导入 {r.label}", i / len(self.repos)))
            src = snaps.get(r.repo)
            if src is None:
                ok_all = False
                emit("log", f"[跳过] {r.label} 不在任何缓存里")
                continue
            dest = self.repo_dir(r)
            dest.mkdir(parents=True, exist_ok=True)
            copied = 0
            for item in src.rglob("*"):
                if not item.is_file():
                    continue
                target = dest / item.relative_to(src)
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(item, target)
                    copied += 1
                except Exception as exc:  # noqa: BLE001
                    emit("log", f"[失败] 复制 {item.name}：{exc}")
            emit("log", f"✓ {r.label} 已导入（{copied} 个文件）")
        self.scan()
        emit("log", "缓存导入完成。" if ok_all else "部分模型未能导入，可改用在线下载。")
        return ok_all

    # ---------- 动作 ----------
    def _action_download(self, params: dict) -> dict:
        job = self.studio.jobs.start("assets", f"下载{self.title}", self.download)
        return {"toast": None} if job else {"error": "已有任务在运行"}

    def _action_import(self, params: dict) -> dict:
        job = self.studio.jobs.start("assets", f"导入{self.title}", self.import_cache)
        return {"toast": None} if job else {"error": "已有任务在运行"}
