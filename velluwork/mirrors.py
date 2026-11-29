"""镜像：一个「源」不是一个东西。

原项目最贵的一课就在这儿——用户以为「换源」是一个开关，实际上装依赖、下载权重、
换 torch 走的是三条完全不同的网络路径，互相不影响。所以这里把「源」做成带类型的
通道（channel），每个通道自己知道三件事：

    怎么规范化地址   normalize()
    怎么落到环境变量  env()
    怎么判断它真的可用  probe()

界面上的 mirror 字段直接由通道生成：预设下拉 + 自定义输入 + 测速 + 自动选最快 +
「将使用：…」实时预览。预览那行是被坑出来的——两个下拉都叫「源」的时候，
只有把拼出来的完整地址摊在眼前，人才不会把权重源当成总开关。

github 通道单独说：国内访问 GitHub 基本靠前缀反代（ghproxy 这类）。这类代理只转
raw / release / archive 和部分 git 请求，不能当成 git 服务器。所以它提供的是
`rewrite()`（改下载直链）和 `git_args()`（给单次 git 调用挂 insteadOf），
不去改用户的全局 git 配置。
"""

from __future__ import annotations

import concurrent.futures
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from .log import get

log = get("mirror")

UA = "velluwork-kit/probe"


# ---------------------------------------------------------------- 地址规范化
def _norm_base(raw: str | None, forbid: tuple[str, ...] = ()) -> tuple[str | None, str]:
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        return None, "地址不能为空"
    if " " in text or "\t" in text:
        return None, "地址里不能有空格"
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        return None, f"只支持 http/https，当前是 {parts.scheme or '空'}"
    if not parts.netloc:
        return None, "地址里缺少域名"
    path = parts.path.rstrip("/")
    for suffix in forbid:
        if path.endswith(suffix):
            return None, f"只填到域名（或反代前缀）即可，不要带 {suffix}"
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")), ""


def norm_plain(raw: str | None) -> tuple[str | None, str]:
    return _norm_base(raw, forbid=("/api", "/resolve"))


def norm_pypi(raw: str | None) -> tuple[str | None, str]:
    """只填域名时补 /simple（PEP 503 的规范入口）；devpi 的 +simple 不动。"""
    url, err = _norm_base(raw, forbid=("/packages",))
    if err:
        return None, err
    parts = urlsplit(url or "")
    path = parts.path
    if not path:
        path = "/simple"
    elif not (path.endswith("/simple") or path.endswith("+simple")):
        path += "/simple"
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")), ""


def norm_torch(raw: str | None, flavors: tuple[str, ...] = ("cu130", "cu128", "cu126", "cpu")) -> tuple[str | None, str]:
    """允许把 /cu128 一起粘进来，这里帮它剥掉。"""
    url, err = _norm_base(raw, forbid=("/torch",))
    if err:
        return None, err
    parts = urlsplit(url or "")
    segs = [s for s in parts.path.split("/") if s]
    if segs and segs[-1].lower() in flavors:
        segs.pop()
    path = "/" + "/".join(segs) if segs else ""
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")), ""


# ---------------------------------------------------------------- 探测
def _get(url: str, timeout: float, headers: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", UA)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(65536)


def probe_pypi(base: str, timeout: float = 6.0) -> dict:
    """探 /pip/ 的 simple 页面：PEP 503 要求必须存在，且只有几十 KB。"""
    target = f"{base.rstrip('/')}/pip/"
    t0 = time.perf_counter()
    try:
        status, body = _get(target, timeout)
        ms = (time.perf_counter() - t0) * 1000
        text = body.decode("utf-8", "replace").lower()
        if status >= 400:
            return {"ok": False, "latency": ms, "detail": f"HTTP {status}"}
        if "pip-" not in text and "<a " not in text:
            return {"ok": False, "latency": ms, "detail": "返回内容不像 simple 索引"}
        return {"ok": True, "latency": ms, "detail": target}
    except urllib.error.HTTPError as exc:
        detail = "HTTP 404（索引路径不对，正常应是 …/simple）" if exc.code == 404 else f"HTTP {exc.code}"
        return {"ok": False, "latency": None, "detail": detail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "latency": None, "detail": f"{type(exc).__name__}：{exc}"}


def probe_npm(base: str, timeout: float = 6.0) -> dict:
    """先试 /-/ping（npm 与 npmmirror 都有），不通再取一个小包的元数据。"""
    root = base.rstrip("/")
    last = ""
    for path in ("/-/ping", "/lodash"):
        t0 = time.perf_counter()
        try:
            status, _ = _get(f"{root}{path}", timeout)
            ms = (time.perf_counter() - t0) * 1000
            if status < 400:
                return {"ok": True, "latency": ms, "detail": f"{root}{path}"}
            last = f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}：{exc}"
    return {"ok": False, "latency": None, "detail": last or "无响应"}


def make_probe_hf(repo: str = "gpt2"):
    def probe(base: str, timeout: float = 6.0) -> dict:
        root = base.rstrip("/")
        for path, method in ((f"/api/models/{repo}", "GET"), (f"/{repo}/resolve/main/config.json", "HEAD")):
            t0 = time.perf_counter()
            try:
                req = urllib.request.Request(f"{root}{path}", method=method)
                req.add_header("User-Agent", UA)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    ms = (time.perf_counter() - t0) * 1000
                    if resp.status < 400:
                        return {"ok": True, "latency": ms, "detail": f"{method} {root}{path}"}
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code}"
            except Exception as exc:  # noqa: BLE001
                last = f"{type(exc).__name__}：{exc}"
        return {"ok": False, "latency": None, "detail": locals().get("last", "无响应")}
    return probe


def make_probe_torch(flavors: tuple[str, ...] = ("cu130", "cu128")):
    def probe(base: str, timeout: float = 6.0) -> dict:
        """探 <基址>/<flavor>/torch/。多花几 KB，但能同时确认「可达」和「这里真有轮子」。

        一个返回 200 的空目录比 404 更骗人——网页下载站就是这样。
        """
        root = base.rstrip("/")
        best: dict | None = None
        for flavor in flavors:
            target = f"{root}/{flavor}/torch/"
            t0 = time.perf_counter()
            try:
                status, body = _get(target, timeout)
                ms = (time.perf_counter() - t0) * 1000
                if status >= 400:
                    continue
                has = b"torch-" in body
                item = {"ok": has, "latency": ms, "detail": target if has else f"{target}（没有 torch 轮子）"}
                if has and (best is None or ms < best["latency"]):
                    best = item
            except Exception as exc:  # noqa: BLE001
                log.debug("轮子源探测失败 %s：%s", target, exc)
        return best or {"ok": False, "latency": None, "detail": "没有可用的 <flavor>/torch/ 目录"}
    return probe


def make_probe_github(slug: str = "git/git"):
    def probe(base: str, timeout: float = 6.0) -> dict:
        """探反代前缀：能不能把 git 的 info/refs 转出去。

        404 也算通——有些代理只转 raw/release，不转 git 协议。这时报「通但不支持 git」，
        比笼统的「不可用」有用。
        """
        prefix = (base or "").strip()
        target = f"{prefix}https://github.com/{slug}/info/refs?service=git-upload-pack"
        t0 = time.perf_counter()
        try:
            status, _ = _get(target, timeout)
            ms = (time.perf_counter() - t0) * 1000
            if status == 200:
                return {"ok": True, "latency": ms, "detail": f"可代理 git 协议（{prefix or '直连'}）"}
            return {"ok": True, "latency": ms,
                    "detail": f"通，但返回 {status}：这个前缀可能只转 raw/release，不转 git"}
        except urllib.error.HTTPError as exc:
            return {"ok": exc.code < 500, "latency": None,
                    "detail": f"HTTP {exc.code}（代理有响应，路径可能未代理）"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "latency": None, "detail": f"{type(exc).__name__}：{exc}"}
    return probe


# ---------------------------------------------------------------- 通道
@dataclass
class Channel:
    """一个源就是一个组件：自己会规范化、会探测、知道该写哪个环境变量。

    组件化在这里不是修辞——`DEFAULT_CHANNELS` 只是「预设组件库」，不是必选项。
    项目绑定哪几个，就只有哪几个出现在界面上、写进环境变量；没绑的通道完全不存在，
    不占配置键、不参与探测。要一个清单里没有的源（内网 devpi、公司 npm 代理），
    自己 new 一个 Channel 传进 `Mirrors(channels=...)` 即可。

    **镜像有两种形态**，用 `mode` 区分（见 `map()`）：

        prefix   https://gh-proxy.org/ + https://github.com/x/y.zip     原链接前拼接
        origin   https://hf-mirror.com/x/y.zip                         取代官方 origin
        base     （默认）镜像是一个目录基址，请求时拼相对路径            pypi / torch

    前两种能用一个完整官方 URL 直接映射；第三种不行，因为子路径也会变
    （阿里云把 `/simple` 搬到 `/pypi/simple`），只能由调用方用 `url(rest)` 拼。
    """

    key: str
    label: str
    presets: list[tuple[str, str]]
    default: str
    normalize: object
    probe: object
    env: object
    hint: str = ""
    preview: object | None = None
    placeholder: str = ""
    switch_label: str = "启用镜像"
    mode: str = "base"

    def values(self) -> list[dict]:
        return [{"label": label, "value": value} for label, value in self.presets]

    def resolve(self, raw: str | None) -> tuple[str | None, str]:
        return self.normalize(raw)  # type: ignore[operator]

    def is_official(self, raw: str | None) -> bool:
        """填的是不是「官方源」。开关没显式存过时，用它推断老配置的意图。"""
        url, err = self.resolve(raw)
        return not err and url == self.default

    def map(self, base: str, target: str) -> str:
        """把一个**完整的官方 URL** 映射成走镜像后要请求的地址。

        只处理 `prefix` / `origin` 两种形态；`base` 型原样返回——它没法通用映射，
        调用方手上本来就有相对路径，用 `Mirrors.url(channel, rest)` 更准。
        """
        if not base or not target.startswith(("http://", "https://")):
            return target

        if self.mode == "prefix":
            head = base.rstrip("/") + "/"
            return target if target.startswith(head) else head + target

        if self.mode == "origin":
            src, mirror = urlsplit(target), urlsplit(base)
            official = urlsplit(self.default).netloc
            # 已经是别的域名就不再套一层（用户可能粘了个反代后的链接）
            if src.netloc and official and src.netloc != official:
                return target
            sub = mirror.path.strip("/")
            path = ("/" + sub + src.path) if sub else src.path
            return urlunsplit((mirror.scheme, mirror.netloc, path, src.query, ""))

        return target


# 值为 None 表示「从环境里删掉」。开关关掉时用得上：只「不写」是不够的，
# 用户 shell 里可能早就 export 了 HF_ENDPOINT，不删就等于开关没关。
def env_pypi(url: str) -> dict:
    return {"PIP_INDEX_URL": url, "UV_DEFAULT_INDEX": url}


def env_npm(url: str) -> dict:
    return {"npm_config_registry": url, "NPM_CONFIG_REGISTRY": url}


def env_hf(url: str) -> dict:
    official = "https://huggingface.co"
    if url.rstrip("/") == official:
        return {"HF_ENDPOINT": None, "HF_HUB_DISABLE_XET": None}
    # Xet 后端不认镜像域名，走镜像必须关掉，否则会卡在 xet-bridge 上
    return {"HF_ENDPOINT": url, "HF_HUB_DISABLE_XET": "1"}


def env_github(prefix: str) -> dict:
    return {"VELLUWORK_GITHUB_PROXY": prefix or None}


def norm_prefix(raw: str | None) -> tuple[str | None, str]:
    """反代前缀：只要求以 / 结尾。空 = 直连（不是错误）。"""
    text = (raw or "").strip()
    if not text:
        return "", ""
    if "://" not in text:
        return None, "反代地址要带 http(s)://，例如 https://gh-proxy.org/"
    return (text if text.endswith("/") else text + "/"), ""


def env_none(url: str) -> dict:
    return {}


DEFAULT_CHANNELS: list[Channel] = [
    Channel(
        key="pypi", label="Python 包源",
        presets=[
            ("官方 PyPI", "https://pypi.org/simple"),
            ("清华 TUNA", "https://pypi.tuna.tsinghua.edu.cn/simple"),
            ("阿里云", "https://mirrors.aliyun.com/pypi/simple"),
            ("中科大 USTC", "https://mirrors.ustc.edu.cn/pypi/simple"),
            ("腾讯云", "https://mirrors.cloud.tencent.com/pypi/simple"),
            ("华为云", "https://repo.huaweicloud.com/repository/pypi/simple"),
        ],
        default="https://pypi.org/simple",
        normalize=norm_pypi, probe=probe_pypi, env=env_pypi,
        hint="只填域名也行，程序自动补 /simple。devpi 的 …/+simple 请填全。",
        placeholder="https://your-mirror.example.com/simple",
    ),
    Channel(
        key="npm", label="npm 源",
        presets=[
            ("官方 registry", "https://registry.npmjs.org"),
            ("npmmirror", "https://registry.npmmirror.com"),
            ("腾讯云", "https://mirrors.cloud.tencent.com/npm"),
            ("华为云", "https://repo.huaweicloud.com/repository/npm"),
        ],
        default="https://registry.npmjs.org",
        normalize=norm_plain, probe=probe_npm, env=env_npm,
        hint="作用于 npm / pnpm 的安装与版本查询。",
        placeholder="https://registry.npmmirror.com",
    ),
    Channel(
        key="hf", label="模型下载源",
        presets=[
            ("官方 huggingface.co", "https://huggingface.co"),
            ("镜像 hf-mirror.com", "https://hf-mirror.com"),
        ],
        default="https://huggingface.co",
        normalize=norm_plain, probe=make_probe_hf(), env=env_hf, mode="origin",
        hint="只填到域名，不要带 /api 或 /resolve。走镜像时会自动关掉 Xet 后端。",
        placeholder="https://hf-mirror.com",
    ),
    Channel(
        key="torch", label="PyTorch 轮子源",
        presets=[
            ("官方 download.pytorch.org", "https://download.pytorch.org/whl"),
            ("上海交大镜像", "https://mirror.sjtu.edu.cn/pytorch-wheels"),
            ("南京大学镜像", "https://mirrors.nju.edu.cn/pytorch/whl"),
        ],
        default="https://download.pytorch.org/whl",
        normalize=norm_torch, probe=make_probe_torch(), env=env_none,
        hint="CUDA 轮子不在 PyPI 上，所以单独一个源；和「模型下载源」互不相干。",
        preview=lambda url: f"{url}/cu130（或 cu128，按驱动挑）",
        placeholder="https://download.pytorch.org/whl",
    ),
    Channel(
        key="github", label="GitHub 反代",
        presets=[
            ("直连", ""),
            ("gh-proxy.org", "https://gh-proxy.org/"),
            ("ghfast.top", "https://ghfast.top/"),
        ],
        default="",
        normalize=norm_prefix, probe=make_probe_github(), env=env_github, mode="prefix",
        hint="只影响本程序发起的下载与 git 调用，不改你的全局 git 配置。"
             "这类代理多数只转 raw / release / archive，不转 git 协议——测速会告诉你是哪种。",
        placeholder="https://gh-proxy.org/",
        switch_label="启用反代",
    ),
]


# ---------------------------------------------------------------- 模块
class Mirrors:
    """镜像通道的注册表：**谁 bind 了，谁才生效**。

    组件的边界画在「通道」上，不画在「镜像」上。所以这里没有全局镜像开关，
    也没有统一镜像页——每个源独立决定用不用，互不牵连。换 pip 源不该影响模型下载，
    给 GitHub 挂反代不该顺手改 npm。这条是刻意的：原项目最贵的教训就是
    用户以为「换源」是一个总开关，实际上三条网络路径完全独立。
    """

    def __init__(self, studio, channels: list[Channel] | None = None, store=None) -> None:
        self.studio = studio
        self.channels = {c.key: c for c in (channels or DEFAULT_CHANNELS)}
        # store 默认是框架自己的 settings；项目有自己的配置文件时传一个只带
        # get / set / ensure / save / data 的薄适配器进来即可（见 docstring 里的示例）。
        self.store = store if store is not None else studio.settings
        self._bound: dict[str, str] = {}
        for ch in self.channels.values():
            studio.action(f"mirror:{ch.key}:probe", self._make_probe(ch))
            studio.action(f"mirror:{ch.key}:auto", self._make_auto(ch))

    # ---------- 绑定 ----------
    def bind(self, channel: str, key: str, enabled: bool | None = None) -> "Mirrors":
        """把通道挂到某个配置键上，此后 apply_env 会用它。

        `enabled=None` 时按老配置推断：填了非官方地址就算启用。
        """
        ch = self.channels[channel]
        self._bound[channel] = key
        self.store.ensure(key, ch.default)
        on_key = f"{key}_on"
        if on_key not in getattr(self.store, "data", {}):
            self.store.ensure(
                on_key, self._infer(channel, key) if enabled is None else bool(enabled))
        return self

    def bind_all(self, mapping: dict[str, str]) -> "Mirrors":
        """`{"hf": "hf_endpoint", "pypi": "py_index"}` 一次挂完。只挂你写的那些。"""
        for channel, key in mapping.items():
            self.bind(channel, key)
        return self

    def bound(self) -> list[str]:
        return list(self._bound)

    # ---------- 开关 ----------
    def switch_key(self, channel: str) -> str:
        key = self._bound.get(channel)
        return f"{key}_on" if key else f"{channel}_on"

    def _infer(self, channel: str, key: str) -> bool:
        """开关没存过时的默认值：填了非官方地址就算启用。

        给老配置用的。升级前只有地址、没有开关，不能让镜像静默失效。
        """
        raw = self.store.get(key)
        return bool((raw or "").strip()) and not self.channels[channel].is_official(raw)

    def enabled(self, channel: str) -> bool:
        key = self._bound.get(channel)
        if not key:
            return False
        on_key = f"{key}_on"
        if on_key in getattr(self.store, "data", {}):
            return bool(self.store.get(on_key))
        return self._infer(channel, key)

    def set_enabled(self, channel: str, on: bool, save: bool = True) -> bool:
        if channel not in self._bound:
            return False
        self.store.set(**{self.switch_key(channel): bool(on)})
        if save:
            self.store.save()
            self.studio.apply_env()
        return True

    # ---------- 取值 ----------
    def raw_value(self, channel: str) -> str:
        """界面上填的地址，不管开关。表单回显用这个——否则关了开关地址就「消失」了。"""
        key = self._bound.get(channel)
        return (self.store.get(key) if key else None) or self.channels[channel].default

    def value(self, channel: str) -> str:
        """**实际生效**的地址。开关关着就是官方源。"""
        ch = self.channels[channel]
        return self.raw_value(channel) if self.enabled(channel) else ch.default

    def url(self, channel: str, rest: str = "") -> str:
        base = self.value(channel).rstrip("/")
        rest = rest.lstrip("/")
        return f"{base}/{rest}" if rest else base

    def active(self) -> dict[str, str]:
        """现在真正在用的通道。写启动日志、结果卡上「走的哪个源」都用它。"""
        return {k: self.value(k) for k in self._bound if self.enabled(k)}

    # ---------- 完整 URL 映射 ----------
    def map(self, target: str, channel: str = "github") -> str:
        """完整官方 URL → 走镜像后要请求的地址。开关关着、或通道是 base 型时原样返回。

        管两种形态：

            prefix  https://gh-proxy.org/ + https://github.com/x/y.zip
            origin  https://huggingface.co/a/b  →  https://hf-mirror.com/a/b

        base 型（pypi / torch）不在这里处理：它们的子路径也会变（阿里云把 `/simple`
        搬到 `/pypi/simple`），只能由调用方用 `url(channel, rest)` 拼——调用方本来
        就握着 rest，比反推可靠。
        """
        if not self.enabled(channel):
            return target
        return self.channels[channel].map(self.value(channel), target)

    def rewrite(self, target: str, channel: str = "github") -> str:
        """`map()` 的旧名，留着不破坏已经这么写的宿主。

        prefix 型会给**任何** http 链接加前缀，所以只传官方链接。
        """
        return self.map(target, channel)

    def git_args(self, channel: str = "github") -> list[str]:
        """给**单次** git 调用挂 insteadOf，不碰全局配置。

            proc.stream(["git", *mirrors.git_args(), "clone", url], emit)

        注意多数 gh 代理只转 raw/release，不转 git 协议——先用「测速」确认
        （它会回「可代理 git 协议」或「通，但只转文件」）。
        """
        prefix = self.value(channel) if self.enabled(channel) else ""
        if not prefix:
            return []
        return ["-c", f"url.{prefix.rstrip('/')}/.insteadOf=https://github.com/"]

    # ---------- 环境变量 ----------
    def apply_env(self, environ) -> None:
        for ch_key, key in self._bound.items():
            ch = self.channels[ch_key]
            on = self.enabled(ch_key)
            raw = self.store.get(key) if on else ch.default
            url, err = ch.resolve(raw)
            if err or url is None:
                # 地址填坏了就退回官方：宁可用慢的，也别把坏地址塞进环境让所有子进程一起坏
                url, _ = ch.resolve(ch.default)
                if url is None:
                    continue
                log.warning("镜像地址无效（%s：%s），已退回官方 %s", ch_key, err or "空", ch.default)
            for k, v in (ch.env(url) or {}).items():  # type: ignore[operator]
                # None = 从环境里删掉。开关关掉时必须删，只「不写」拦不住用户 shell 里已有的值
                if v is None:
                    environ.pop(k, None)
                else:
                    environ[k] = str(v)

    # ---------- 表单字段 ----------
    def field(self, channel: str, key: str, label: str | None = None, **over) -> dict:
        """生成一个镜像字段。开关和字段一起下发，前端不用认识通道有哪些。"""
        ch = self.channels[channel]
        if self._bound.get(channel) != key:
            self.bind(channel, key)
        raw = self.raw_value(channel)
        preview = ""
        if ch.preview and raw:
            try:
                preview = ch.preview(raw)  # type: ignore[operator]
            except Exception:
                preview = ""
        data = {
            "type": "mirror",
            "key": key,
            "label": label or ch.label,
            "value": raw,
            "presets": ch.values(),
            "custom_label": "自定义…",
            "hint": ch.hint,
            "placeholder": ch.placeholder or ch.default or "https://…",
            "preview": f"将使用：{preview}" if preview else "",
            "probe_action": f"mirror:{channel}:probe",
            "auto_action": f"mirror:{channel}:auto",
            "switch_key": self.switch_key(channel),
            "switch_label": ch.switch_label,
            "enabled": self.enabled(channel),
            "off_text": ("未启用，直接连官方" if not ch.default
                         else f"未启用，直接用官方源：{ch.default}"),
        }
        data.update(over)
        return data

    def fields(self, channels: list[str] | tuple[str, ...],
               keys: dict[str, str] | None = None, **over) -> list[dict]:
        """一次生成多个字段，只生成你列的那些通道。

            fields=[..., *st.mirrors.fields(["hf", "pypi"], {"hf": "hf_endpoint"})]

        没列的通道不会被 bind，也就不会写进环境变量——这就是「按需取用」。
        """
        keys = keys or {}
        return [self.field(ch, keys.get(ch) or f"{ch}_source", **over) for ch in channels]

    # ---------- 动作 ----------
    def _make_probe(self, ch: Channel):
        def run(params: dict) -> dict:
            raw = (params or {}).get("value")
            url, err = ch.resolve(raw)
            if err or not url:
                return {"error": err or "地址为空"}
            res = ch.probe(url, 6.0)  # type: ignore[operator]
            if res.get("ok"):
                return {"note": f"✓ {res['latency']:.0f} ms", "note_tone": "ok",
                        "note_detail": res.get("detail", "")}
            return {"note": "✗ 不可用", "note_tone": "bad",
                    "note_detail": res.get("detail", ""), "toast": None}
        return run

    def _make_auto(self, ch: Channel):
        def run(params: dict) -> dict:
            targets = [(label, value) for label, value in ch.presets]
            key = self._bound.get(ch.key)
            results: list[tuple[str, str, float]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets) or 1) as pool:
                futures = {pool.submit(ch.probe, value, 5.0): (label, value) for label, value in targets}
                for fut in concurrent.futures.as_completed(futures):
                    label, value = futures[fut]
                    try:
                        res = fut.result()
                    except Exception:
                        continue
                    if res.get("ok") and res.get("latency") is not None:
                        results.append((label, value, res["latency"]))
            if not results:
                return {"error": "预设源都不可用，可能需要代理或换自定义地址"}
            label, value, ms = min(results, key=lambda x: x[2])
            if key:
                self.store.set(**{key: value})
                self.set_enabled(ch.key, True)   # 内部会 save + apply_env
            return {"value": value, "switch_key": self.switch_key(ch.key), "enabled": True,
                    "note": f"✓ {label} · {ms:.0f} ms",
                    "toast": {"text": f"已选 {label}（{ms:.0f} ms），并已启用", "tone": "ok"}}
        return run
