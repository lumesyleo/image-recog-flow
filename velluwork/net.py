"""调 HTTP 服务：POST JSON（可取消）、GET、探活。只用标准库。

为什么单独拎出来：模型服务（本地 llama.cpp / Ollama / vLLM / LM Studio，或远程
OpenAI / Anthropic / Gemini）都是「JSON 进出 + 可能很慢 + 要鉴权头」的组合，
于是每个项目都要重写一遍重试、超时、以及最难的那一项——**取消**。

取消之所以难：`urlopen(...).read()` 一旦卡住，只能等超时。所以这里的做法是把请求
放到工作线程，主线程按 0.2 秒切片等它，并盯着取消标志；一取消就把响应对象关掉，
阻塞在 read 上的线程立刻抛错退出，请求真的断了，而不是「假装取消、回调还在跑」。
HardStop 注入同样走这条路：异常从 join 里冒出来时，finally 里会关掉连接。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

UA = "velluwork-kit/0.1"


class Aborted(Exception):
    """调用方取消（或任务被强制停止）。业务侧应当把它当成「取消」而不是「失败」。"""


class HttpError(RuntimeError):
    """HTTP 层失败。带上状态码和响应体片段，方便日志里直接看出是模型没加载还是参数错。"""

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _open(url: str, data: bytes | None, timeout: float, headers: dict | None = None):
    base = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": UA,
    }
    # 调用方给的头覆盖默认值：Anthropic 的 x-api-key、远程服务的 Authorization 都走这里。
    if headers:
        base.update({str(k): str(v) for k, v in headers.items() if v is not None})
    req = urllib.request.Request(url, data=data, headers=base)
    return urllib.request.urlopen(req, timeout=timeout)


def _sleep(seconds: float, cancel) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if cancel is not None and cancel.is_set():
            raise Aborted("已取消")
        time.sleep(min(0.1, max(0.0, end - time.monotonic())))


def post_json(url: str, payload: dict, timeout: float = 60, retries: int = 3,
              cancel=None, on_retry=None, headers: dict | None = None) -> dict:
    """POST 一个 JSON，返回解析后的 dict。

    - `cancel`：threading.Event。置位后在 0.2 秒内抛 Aborted 并断开连接。
    - `retries`：总尝试次数（1 = 不重试）。4xx 不重试（参数错，重试也一样）。
    - `on_retry(第几次, 异常)`：每次重试前回调，用来往日志里写一行。
    - `headers`：附加请求头，覆盖默认的 Content-Type / Accept / User-Agent。
      远程 API 的鉴权头（Authorization、x-api-key）从这里传。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    attempts = max(1, int(retries or 1))
    last: BaseException | None = None

    for attempt in range(1, attempts + 1):
        if cancel is not None and cancel.is_set():
            raise Aborted("已取消")

        holder: dict = {}
        box: dict = {}

        def worker() -> None:
            try:
                with _open(url, body, timeout, headers) as resp:
                    holder["resp"] = resp
                    box["raw"] = resp.read()
            except BaseException as exc:  # noqa: BLE001 —— 交给主线程判断
                box["err"] = exc

        thread = threading.Thread(target=worker, daemon=True, name="studio-http")
        thread.start()
        try:
            while thread.is_alive():
                thread.join(0.2)
                if cancel is not None and cancel.is_set():
                    raise Aborted("已取消")
        except BaseException:
            # 取消 / 强制停止：关掉连接，让还卡在 read() 的线程立刻退出
            resp = holder.get("resp")
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            raise

        if "raw" in box:
            raw: bytes = box["raw"]
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                raise HttpError(f"响应不是 JSON：{raw[:200].decode('utf-8', 'replace')}") from None
            if not isinstance(data, dict):
                raise HttpError(f"响应不是对象：{type(data).__name__}")
            return data

        err = box.get("err")
        if isinstance(err, urllib.error.HTTPError):
            detail = ""
            try:
                detail = err.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            last = HttpError(f"HTTP {err.code}：{detail or err.reason}", err.code, detail)
            if 400 <= err.code < 500:      # 参数/鉴权问题，重试没意义
                raise last
        elif isinstance(err, BaseException):
            last = err
        else:
            last = HttpError("请求失败：没有响应")

        if attempt < attempts:
            if on_retry:
                try:
                    on_retry(attempt, last)
                except Exception:
                    pass
            _sleep(min(8.0, 1.5 * attempt), cancel)

    raise last if last else HttpError("请求失败")


def base_url(url: str) -> str:
    """从 `/v1/chat/completions` 退到 `/v1`，用来拼 `/models` 探活。

    本地模型的地址填法五花八门（有的带 /v1，有的直达 /completions），
    探活只关心「服务在不在」，所以统一退到根上再问。
    """
    url = (url or "").strip().rstrip("/")
    for tail in ("/chat/completions", "/completions"):
        if url.endswith(tail):
            return url[: -len(tail)]
    return url


def get_json(url: str, timeout: float = 5, headers: dict | None = None) -> dict | None:
    """GET 一个 JSON。失败返回 None（探活用，不抛异常）。"""
    try:
        with _open(url, None, timeout, headers) as resp:
            raw = resp.read()
        data = json.loads(raw.decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def probe(url: str, timeout: float = 3, headers: dict | None = None) -> tuple[bool, str]:
    """探活：能不能连上。返回 (通不通, 一句人话)。

    注意 4xx 也算「通」——服务在跑，只是这个路径不存在。探活关心的是「有没有人应答」，
    不是「这个接口对不对」，否则 401 的 Ollama 会被误报成「没启动」。
    """
    try:
        with _open(url, None, timeout, headers) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return True, f"HTTP {exc.code}（服务可达）"
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        text = str(exc) or name
        return False, f"{name}：{text}"
