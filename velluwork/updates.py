"""检查更新：三个不能按「版本号大小」直接比的东西。

1. **torch 不能看 PyPI。** PyPI 上的 torch 是 CPU 版，版本号还可能比 CUDA 索引里的更新。
   照 PyPI 提示「有新版」，用户一点就把 CUDA 版换成了 CPU 版，显卡白装。
2. **git 装的包版本号永远不变。** 长期停在 pyproject 里写死的那个版本，`pip show`
   永远显示「已是最新」。真正的判据是 direct_url.json 里记的 commit_id。
3. **PyPI 的版本比较是 PEP 440。** 这里不引入 packaging，用一个够用的比较器：
   1.0rc1 < 1.0、1.0 < 1.0.1、本地版本段 +cu130 单独拆出来比。够判断「有没有新版」，
   不用于依赖求解。
"""

from __future__ import annotations

import concurrent.futures
import html as htmllib
import importlib.metadata as md
import json
import re
import shutil
import time
import urllib.request
from dataclasses import dataclass, field

from .log import get
from .panels import ListPanel

log = get("updates")

STATUS_OK = "ok"
STATUS_NEW = "new"
STATUS_UNKNOWN = "unknown"
STATUS_MISSING = "missing"

UA = "velluwork-kit/updates"


# ---------------------------------------------------------------- 版本
_TOK = re.compile(r"([0-9]+)|([A-Za-z]+)")


def ver_key(text: str) -> tuple:
    core = str(text).split("+")[0].strip().lower().replace("_", ".").replace("-", ".")
    out: list[tuple] = []
    for chunk in core.split("."):
        if not chunk:
            continue
        m = re.match(r"(\d+)(.*)$", chunk)
        if m:
            out.append((1, int(m.group(1)), ""))
            rest = m.group(2)
            if rest:
                out.append((0, 0, rest))
        else:
            out.append((0, 0, chunk))
    return tuple(out)


def ver_gt(a: str, b: str) -> bool:
    ka, kb = ver_key(a), ver_key(b)
    n = max(len(ka), len(kb))
    pad = (1, 0, "")
    ka = ka + (pad,) * (n - len(ka))
    kb = kb + (pad,) * (n - len(kb))
    return ka > kb


def local_tag(version: str) -> str:
    return version.split("+", 1)[1] if "+" in version else ""


def base_version(version: str) -> str:
    return version.split("+", 1)[0]


def _ver_from_filename(name: str) -> str | None:
    name = name.split("#", 1)[0].split("?", 1)[0].strip()
    if name.endswith(".whl"):
        parts = name[:-4].split("-")
        return parts[1] if len(parts) >= 5 else None
    for suffix in (".tar.gz", ".tar.bz2", ".tgz", ".zip"):
        if name.endswith(suffix):
            stem = name[: -len(suffix)]
            return stem.rsplit("-", 1)[1] if "-" in stem else None
    return None


def _get(url: str, timeout: float = 12.0, accept: str | None = None) -> bytes:
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", UA)
    if accept:
        req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(4 * 1024 * 1024)


def index_versions(index: str, name: str, timeout: float = 12.0) -> list[str]:
    """从 PEP 503 索引页读某个包的全部版本。索引页的链接文字就是文件名。"""
    base = (index or "").rstrip("/")
    url = f"{base}/{re.sub(r'[-_.]+', '-', name).lower()}/"
    body = _get(url, timeout).decode("utf-8", "replace")
    found: set[str] = set()
    for text in re.findall(r">([^<>]{3,200})</a>", body):
        ver = _ver_from_filename(text)
        if ver:
            found.add(ver)
    return sorted(found, key=ver_key)


def latest_of(versions: list[str]) -> str | None:
    """优先稳定版；全是预发布才用预发布。"""
    stable = [v for v in versions if not re.search(r"(a|b|rc|dev|alpha|beta)[.\-]?\d*$", v.lower())]
    pool = stable or versions
    return max(pool, key=ver_key) if pool else None


# ---------------------------------------------------------------- 结构
@dataclass
class Update:
    key: str
    label: str
    installed: str | None
    latest: str | None
    status: str
    detail: str
    action: str | None = None
    action_label: str = ""
    kind: str = "pypi"
    extra: dict = field(default_factory=dict)


def _pkg_version(name: str) -> str | None:
    try:
        return md.version(name)
    except Exception:
        return None


def check_pypi(index: str, name: str, label: str | None = None, timeout: float = 12.0) -> Update:
    label = label or name
    installed = _pkg_version(name)
    try:
        versions = index_versions(index, name, timeout)
    except Exception as exc:  # noqa: BLE001
        return Update(name, label, installed, None, STATUS_UNKNOWN,
                      f"查不到最新版本（{type(exc).__name__}）")
    latest = latest_of(versions)
    if not installed:
        return Update(name, label, None, latest, STATUS_MISSING,
                      "未安装", f"install:{name}", "安装")
    if not latest:
        return Update(name, label, installed, None, STATUS_UNKNOWN, "索引里没有可用版本")
    if ver_gt(latest, installed):
        return Update(name, label, installed, latest, STATUS_NEW,
                      f"可更新 {installed} → {latest}", f"update:{name}", "更新")
    same = ver_key(latest) == ver_key(installed)
    return Update(name, label, installed, latest, STATUS_OK,
                  "已是最新" if same else "已是最新（本地版本更高）")


# ---------------------------------------------------------------- GitHub
def github_head(repo: str, proxy: str = "", timeout: float = 12.0) -> tuple[str, str, str, str] | None:
    """远端 HEAD。三条通道依次试：Atom → REST → 本机 git。

    Atom 不限流、不用 token，实测量快；API 偶尔被限流；本机 git 是最后兜底。
    代理前缀只加在 https://github.com 前面，REST 域名不动（多数前缀不转 api.github.com）。
    """
    slug = repo.replace("https://github.com/", "").strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    try:
        body = _get(f"{proxy}https://github.com/{slug}/commits/main.atom", timeout,
                    accept="application/atom+xml").decode("utf-8", "replace")
        m = re.search(r"Grit::Commit/([0-9a-f]{40})", body)
        if m:
            entry = body.split("<entry>", 1)[1] if "<entry>" in body else body
            date = ""
            dm = re.search(r"<updated>([^<]+)</updated>", entry)
            if dm:
                date = dm.group(1)
            title = ""
            tm = re.search(r"<title[^>]*>\s*(.+?)\s*</title>", entry, re.S)
            if tm:
                title = htmllib.unescape(re.sub(r"<[^>]+>", "", tm.group(1))).strip()
            return m.group(1), date, title, "atom"
    except Exception as exc:  # noqa: BLE001
        log.debug("Atom 查询失败：%s", exc)
    try:
        data = json.loads(_get(f"https://api.github.com/repos/{slug}/commits?per_page=1", timeout))
        item = data[0]
        return (item["sha"], item.get("commit", {}).get("committer", {}).get("date", ""),
                (item.get("commit", {}).get("message") or "").splitlines()[0], "api")
    except Exception as exc:  # noqa: BLE001
        log.debug("GitHub API 查询失败：%s", exc)
    git = shutil.which("git")
    if git:
        import subprocess

        try:
            args = [git]
            if proxy:
                args += ["-c", f'url.{proxy}https://github.com/.insteadOf=https://github.com/']
            args += ["ls-remote", f"https://github.com/{slug}", "HEAD"]
            out = subprocess.run(args, capture_output=True, text=True, timeout=20,
                                 creationflags=0x08000000 if __import__("os").name == "nt" else 0)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.split()[0], "", "", "git"
        except Exception as exc:  # noqa: BLE001
            log.debug("git ls-remote 失败：%s", exc)
    return None


def installed_commit(dist: str | None) -> str | None:
    """pip 从 git 装的时候会把 commit 记在 direct_url.json 里。"""
    if not dist:
        return None
    try:
        raw = md.distribution(dist).read_text("direct_url.json")
        if not raw:
            return None
        return (json.loads(raw).get("vcs_info") or {}).get("commit_id")
    except Exception:
        return None


# ---------------------------------------------------------------- 模块
class Updates:
    def __init__(self, studio, title: str = "依赖更新", col: str = "left",
                 pid: str = "updates", readonly: bool = False) -> None:
        self.studio = studio
        self.readonly = readonly
        self._specs: list[tuple] = []
        self._last: list[Update] = []
        self.panel = ListPanel(studio, pid, title=title, col=col, empty="尚未检查",
                               actions=[])
        studio.view.add_panel(self.panel)
        studio.action("updates:check", self._check_action)
        studio.action("updates:install", self._install_action)
        studio.action("__update_one", self._install_one_action)

    # ---------- 登记 ----------
    def pypi(self, name: str, label: str | None = None) -> "Updates":
        self._specs.append(("pypi", name, label or name))
        return self

    def github(self, repo: str, label: str | None = None, dist: str | None = None) -> "Updates":
        self._specs.append(("github", repo, label or repo, dist))
        return self

    # ---------- 检查 ----------
    def check(self, emit=None) -> list[Update]:
        index = self.studio.mirrors.value("pypi") if "pypi" in self.studio.mirrors.channels else ""
        proxy = self.studio.mirrors.value("github") if "github" in self.studio.mirrors.channels else ""
        if emit:
            emit("log", f"检查依赖更新 · 包索引 {index or '（未配置）'}")
        jobs = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for spec in self._specs:
                if spec[0] == "pypi":
                    jobs.append((spec[1], pool.submit(check_pypi, index, spec[1], spec[2])))
                else:
                    jobs.append((spec[2], pool.submit(self._check_github, spec[1], spec[2], spec[3], proxy)))
            items = []
            for name, fut in jobs:
                try:
                    items.append(fut.result())
                except Exception as exc:  # noqa: BLE001
                    items.append(Update(name, name, _pkg_version(name), None, STATUS_UNKNOWN,
                                        f"检查失败：{type(exc).__name__}"))
        self._last = items
        self.render()
        if emit:
            news = [u for u in items if u.status == STATUS_NEW]
            emit("log", f"检查完成：{len(news)} 项可更新 / 共 {len(items)} 项")
            for u in news:
                emit("log", f"  · {u.label}  {u.detail}")
        return items

    def _check_github(self, repo: str, label: str, dist: str | None, proxy: str) -> Update:
        cur = installed_commit(dist) if dist else None
        head = github_head(repo, proxy)
        short = (cur or "")[:7] or "未知"
        if head is None:
            return Update(repo, label, None, None, STATUS_UNKNOWN,
                          f"本地提交 {short} · 暂时连不上 GitHub", kind="git")
        sha, date, title, _src = head
        if cur and sha.startswith(cur[:7]):
            return Update(repo, label, short, sha[:7], STATUS_OK,
                          f"已是最新（提交 {sha[:7]}）", kind="git")
        detail = f"有新提交 {sha[:7]}"
        if date:
            detail += f"（{date[:10]}）"
        if title:
            detail += f" · {title[:36]}"
        return Update(repo, label, short, sha[:7], STATUS_NEW, detail,
                      f"update:{repo}", "更新", kind="git")

    # ---------- 渲染 ----------
    def render(self) -> None:
        items = []
        for u in self._last:
            entry = {
                "label": u.label,
                "status": {"ok": "", "new": "warn", "unknown": "", "missing": "fail"}.get(u.status, ""),
                "detail": u.detail,
            }
            if not self.readonly and u.status in (STATUS_NEW, STATUS_MISSING) and u.action:
                entry["action"] = "__update_one"
                entry["action_label"] = u.action_label or "更新"
                entry["params"] = {"spec": u.key, "kind": u.kind, "latest": u.latest}
            else:
                entry["value"] = u.installed or "—"
            items.append(entry)
        news = sum(1 for u in self._last if u.status == STATUS_NEW)
        note = f"{news} 项可更新" if news else ("全部为最新" if self._last else "")
        self.panel.set_items(items)
        self.panel.data["actions"] = [
            {"id": "updates:check", "label": "检查", "icon": "bi-arrow-repeat", "style": "ghost", "needs_idle": True},
        ]
        if news and not self.readonly:
            self.panel.data["actions"].append(
                {"id": "updates:install", "label": "全部更新", "icon": "bi-cloud-download", "style": "outline",
                 "needs_idle": True})
        self.panel.note = note
        self.panel.bump()

    # ---------- 动作 ----------
    def _check_action(self, params: dict) -> dict:
        job = self.studio.jobs.start("update-check", "检查更新", lambda emit, cancel: (self.check(emit), True)[1])
        return {"toast": None} if job else {"error": "已有任务在运行"}

    def _install_one_action(self, params: dict) -> dict:
        spec = params.get("spec")
        latest = params.get("latest")
        kind = params.get("kind", "pypi")
        if not spec:
            return {"error": "缺少目标"}

        def run(emit, cancel):
            if kind == "git":
                from .pkg import install_git
                ok = install_git(self.studio, spec, emit, cancel)
            else:
                ok = self.studio.packages.install([f"{spec}=={latest}" if latest else spec], emit, cancel)
            if ok:
                emit("log", "✓ 更新完成。重启程序后新版本才会生效。")
                self.check()
            return ok

        job = self.studio.jobs.start("update", f"更新 {spec}", run)
        return {"toast": None} if job else {"error": "已有任务在运行"}

    def _install_action(self, params: dict) -> dict:
        pending = [u for u in self._last if u.status == STATUS_NEW]
        if not pending:
            return {"error": "没有可更新的项"}

        def run(emit, cancel):
            total = len(pending)
            ok_all = True
            for i, u in enumerate(pending, start=1):
                if cancel.is_set():
                    return False
                emit("progress", {"overall": (i - 1) / total,
                                  "overall_text": f"更新 {i}/{total} · {u.label}",
                                  "current": 0.0, "current_text": u.label})
                emit("log", f"──── {u.label}（当前 {u.installed or '未安装'}）────")
                if u.kind == "git":
                    from .pkg import install_git
                    ok = install_git(self.studio, u.key, emit, cancel)
                else:
                    ok = self.studio.packages.install(
                        [f"{u.key}=={u.latest}" if u.latest else u.key], emit, cancel)
                ok_all = ok_all and ok
                emit("progress", {"overall": i / total,
                                  "overall_text": f"更新 {i}/{total}",
                                  "current": 1.0,
                                  "current_text": f"{u.label} · {'完成' if ok else '失败'}"})
            self.check(emit)
            return ok_all

        job = self.studio.jobs.start("update", "更新依赖", run)
        return {"toast": None} if job else {"error": "已有任务在运行"}
