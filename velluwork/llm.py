"""多接口格式的模型调用：OpenAI / Anthropic / Gemini。只用标准库 + net。

为什么放在框架里：payload 长什么样、鉴权头叫什么、响应从哪个字段抠——这些是
「接口格式」的知识，跟具体业务（识别图片、翻译、写摘要）无关。任何要调模型的
项目都得写一遍，写错了还很难查（401 说成服务没起来、响应结构变了说成模型没输出）。
这里把它收成一张表 + 四个纯函数，`chat()` 只负责穿线。

设计边界：

* 不认识 `Studio`，不读配置，不发 `emit`。签名里全是普通参数，剥壳后照样能调。
* 图片传 base64 裸串（不带 `data:` 前缀），由调用方决定怎么编码、缩到多大。
* 鉴权头从 `api_key` 生成；没填就不加，本地服务不需要 key。
* 探活时 4xx 算「通」——见 `net.probe`，鉴权失败和服务没起来要分得开。

支持的格式：

| key | 接口 | 鉴权 | 图片字段 |
| --- | --- | --- | --- |
| `openai` | `/v1/chat/completions` | `Authorization: Bearer` | `image_url.url` = data URI |
| `anthropic` | `/v1/messages` | `x-api-key` + `anthropic-version` | `image.source` = base64 |
| `gemini` | `:generateContent` | `x-goog-api-key` | `inline_data` = base64 |
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from . import net

# 常见的默认端点。用户填了 api_url 就以用户填的为准，这些只用于表单占位和「套用预设」。
DEFAULTS = {
    "openai": {
        "label": "OpenAI 兼容",
        "api_url": "https://api.openai.com/v1/chat/completions",
        "model": "gpt-4o-mini",
        "hint": "OpenAI / DeepSeek / 通义 / 智谱 / llama.cpp / Ollama / LM Studio 都用这一档",
    },
    "anthropic": {
        "label": "Anthropic",
        "api_url": "https://api.anthropic.com/v1/messages",
        "model": "claude-sonnet-4-5",
        "hint": "Claude 系列，需要 x-api-key",
    },
    "gemini": {
        "label": "Google Gemini",
        "api_url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
        "model": "gemini-2.0-flash",
        "hint": "Gemini 系列，需要 Google AI Studio 的 key",
    },
}


def choices() -> list[dict]:
    """给 `select` 字段直接用的选项列表。"""
    return [{"label": f"{v['label']} · {v['hint']}", "value": k} for k, v in DEFAULTS.items()]


def normalize(key: str) -> str:
    key = (key or "").strip().lower()
    return key if key in DEFAULTS else "openai"


def defaults(key: str) -> dict:
    return dict(DEFAULTS[normalize(key)])


def auth_headers(key: str, api_key: str = "") -> dict:
    """生成鉴权头。key 为空时返回空字典，本地服务不至于被塞一个 Bearer。"""
    key = normalize(key)
    token = str(api_key or "").strip()
    if not token:
        return {}
    if key == "anthropic":
        # anthropic-version 是必填的，没它请求会被拒
        return {"x-api-key": token, "anthropic-version": "2023-06-01"}
    if key == "gemini":
        return {"x-goog-api-key": token}
    return {"Authorization": f"Bearer {token}"}


def build_payload(key: str, *, model: str, prompt: str,
                  image_b64: str | None = None, media_type: str = "image/jpeg",
                  system: str = "", max_tokens: int = 2048,
                  temperature: float = 0.1) -> dict:
    """按接口格式拼请求体。`image_b64` 是裸 base64，不带 data URI 前缀。"""
    key = normalize(key)
    text = str(prompt or "")
    model = str(model or "")

    if key == "anthropic":
        content: list[dict] = [{"type": "text", "text": text}]
        if image_b64:
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": media_type, "data": image_b64,
            }})
        body: dict = {
            "model": model,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "messages": [{"role": "user", "content": content}],
        }
        if system:
            body["system"] = str(system)
        return body

    if key == "gemini":
        parts: list[dict] = [{"text": text}]
        if image_b64:
            parts.append({"inline_data": {"mime_type": media_type, "data": image_b64}})
        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "maxOutputTokens": int(max_tokens),
                "temperature": float(temperature),
            },
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": str(system)}]}
        return body

    # OpenAI 兼容：llama.cpp / Ollama / LM Studio / 各家云 API 都是这一套
    content = [{"type": "text", "text": text}]
    if image_b64:
        content.append({"type": "image_url", "image_url": {
            "url": f"data:{media_type};base64,{image_b64}",
        }})
    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": str(system)})
    messages.append({"role": "user", "content": content})
    return {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
    }


def extract_text(key: str, data: dict) -> str:
    """从响应里抠出模型输出。结构变了就报清楚哪一层没找到。"""
    key = normalize(key)
    try:
        if key == "anthropic":
            # content 是块数组，可能有 thinking / tool_use，只拼 text 块
            return "".join(
                str(b.get("text", "")) for b in data["content"]
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
        if key == "gemini":
            return "".join(
                str(p.get("text", ""))
                for c in data["candidates"]
                for p in (c.get("content") or {}).get("parts", [])
                if isinstance(p, dict) and p.get("text")
            ).strip()
        return str(data["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        raise RuntimeError(
            f"{key} 响应里没有可提取的文本：{str(data)[:200]}"
        ) from None


def extract_models(key: str, data: dict) -> list[str]:
    """从 /models 响应里取模型 id。三家字段名不一样。"""
    key = normalize(key)
    if key == "gemini":
        return [str(m["name"]).removeprefix("models/")
                for m in (data.get("models") or [])
                if isinstance(m, dict) and m.get("name")]
    return [str(m["id"]) for m in (data.get("data") or [])
            if isinstance(m, dict) and m.get("id")]


def models_url(key: str, api_url: str) -> str:
    """从对话端点推出模型列表端点。填错地址时给出可读的报错。"""
    key = normalize(key)
    url = str(api_url or "").strip()
    if not url:
        raise ValueError("接口地址是空的")

    if key == "gemini":
        # .../models/gemini-2.0-flash:generateContent -> .../models
        cut = url.split(":generateContent", 1)[0]
        if "/models/" in cut:
            return cut.split("/models/", 1)[0] + "/models"
        return cut.rstrip("/")

    if key == "anthropic":
        base = url.rstrip("/")
        if base.endswith("/messages"):
            base = base[:-len("/messages")]
        if not base.endswith("/v1"):
            base += "/v1"
        return base + "/models"

    # OpenAI 兼容：net.base_url 已从 /chat/completions 退到 /v1
    base = net.base_url(url)
    return base + "/models" if not base.endswith("/models") else base


# ================================================================ 服务端能力的适配
#
# 这里放的是「有些服务有、有些没有」的那部分差异。与其让每个应用各自判断，
# 不如在框架里一次说清，调用方只管发请求。
#
# 眼下这一条：llama.cpp 的 router 模式（启动参数 --models-preset）。
#
#   * 模型不在显存里时，请求会被拒：HTTP 400 {"error":{"message":"model is not loaded"}}
#   * 服务根上有个非标准端点能显式加载：POST {根}/models/load  body {"model": "名字"}
#   * 加载要时间（几秒到几分钟），加载期间状态是 loading，请求会得到 HTTP 503
#   * 同一时刻通常只留一个模型（--models-max 1），换个模型会把上一个卸载掉
#
# 别的服务（远程 API、Ollama、LM Studio）没有这套机制，一律当没这回事。

def chat_endpoint(key: str, api_url: str) -> str:
    """把「接口地址」规整成真正的对话端点。

    填地址的写法五花八门：有人写全 `.../v1/chat/completions`，有人只写到 `/v1`。
    少写半截的后果很隐蔽——`/v1` 会得到 404（File Not Found），用户看到的却是
    「接口连不上」，其实是自己漏写了。这里只补最确定的那一种（结尾是 `/v1`），
    其余原样放过，不去猜远程服务的路径。
    """
    key = normalize(key)
    url = str(api_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("接口地址是空的")
    if key == "openai" and url.endswith("/v1"):
        return url + "/chat/completions"
    if key == "anthropic" and url.endswith("/v1"):
        return url + "/messages"
    return url


def router_root(api_url: str) -> str:
    """从对话端点退到服务根（去掉末尾的 /v1）。"""
    base = net.base_url(str(api_url or "")).rstrip("/")
    if base.endswith("/v1"):
        return base[:-3]
    return base


def model_status(api_url: str, model: str, *, timeout: float = 8) -> tuple[str, str]:
    """查模型在服务里的状态。返回 (状态, 说明)。

    状态用服务自己的说法：loaded / loading / unloaded / missing / unknown。
    服务不提供这层信息时给 unknown，调用方据此决定要不要管。
    """
    name = str(model or "").strip()
    data = net.get_json(models_url("openai", api_url), timeout=float(timeout))
    if not data:
        return "unknown", "服务没给出模型状态"
    for m in (data.get("data") or []):
        if not isinstance(m, dict) or str(m.get("id") or "") != name:
            continue
        status = m.get("status")
        if isinstance(status, dict) and status.get("value"):
            value = str(status["value"])
            return value, value
        return "unknown", "服务没给出模型状态"
    names = extract_models("openai", data)
    return "missing", ("这台服务上没有「%s」；现有的是：%s"
                        % (name, "、".join(names[:6]) or "（空）"))


def ensure_loaded(api_url: str, model: str, *, timeout: float = 300,
                  cancel=None, on_status=None) -> str:
    """确保模型已经加载进服务。返回一句人话（给日志用）。

    服务没有这个能力时原样返回——不认识就当没这回事，不给用户添乱。
    模型名压根不在服务里时抛 ValueError，消息说清现有的是哪些。
    """
    name = str(model or "").strip()
    if not name:
        return "没有模型名"

    state, detail = model_status(api_url, name)
    if state == "loaded":
        return f"模型已在服务里：{name}"
    if state == "missing":
        raise ValueError(detail)
    if state == "unknown":
        return f"服务不提供模型状态，按原样发请求：{name}"

    if state == "unloaded":
        load_url = router_root(api_url) + "/models/load"
        try:
            net.post_json(load_url, {"model": name}, timeout=30, retries=1)
        except net.HttpError as exc:
            raise ValueError(
                f"这个服务没有「加载模型」的能力（{load_url} → HTTP {exc.status}）。"
                f"请在服务那边手动加载模型，或去掉启动参数 --no-models-autoload"
            ) from None
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"加载模型失败：{exc}") from None

    # 加载要时间：几秒到几分钟不等，取决于模型大小和磁盘
    deadline = time.monotonic() + max(30.0, float(timeout))
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            raise net.Aborted("已取消")
        state, detail = model_status(api_url, name)
        if state == "loaded":
            return f"模型已加载：{name}"
        if state == "missing":
            raise ValueError(detail)
        if on_status:
            try:
                on_status(state)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1.0)
    raise ValueError(f"等了 {int(timeout)} 秒模型还没加载完（当前：{state}）")


def _is_model_not_loaded(exc: Exception) -> bool:
    """这个错是不是「模型不在服务里 / 正在加载」。"""
    status = getattr(exc, "status", None)
    text = f"{getattr(exc, 'body', '') or ''} {exc}".lower()
    if status == 400 and ("not loaded" in text or "model is not" in text):
        return True
    if status == 503 and "loading" in text:
        return True
    return False


def chat(key: str, api_url: str, *, model: str, prompt: str,
         image_b64: str | None = None, media_type: str = "image/jpeg",
         api_key: str = "", system: str = "", max_tokens: int = 2048,
         temperature: float = 0.1, timeout: float = 60, retries: int = 3,
         cancel=None, on_retry=None) -> str:
    """问一次模型，返回文本。异常交给调用方处理（net.Aborted 表示取消）。

    兜底一件事：服务是 llama.cpp 的 router 模式、而模型还没加载进显存时，
    请求会被拒成 HTTP 400 "model is not loaded"。这里自动把它加载上再来一次，
    调用方不用管自己连的是哪一种服务。
    """
    key = normalize(key)
    payload = build_payload(
        key, model=model, prompt=prompt, image_b64=image_b64,
        media_type=media_type, system=system,
        max_tokens=max_tokens, temperature=temperature,
    )
    url = chat_endpoint(key, api_url)
    heads = auth_headers(key, api_key)

    def send() -> dict:
        return net.post_json(
            url, payload,
            timeout=float(timeout), retries=int(retries),
            cancel=cancel, on_retry=on_retry, headers=heads,
        )

    try:
        data = send()
    except net.HttpError as exc:
        if not _is_model_not_loaded(exc):
            raise
        note = ensure_loaded(api_url, model,
                             timeout=max(120.0, float(timeout)), cancel=cancel)
        if on_retry:
            try:
                on_retry(0, exc)
            except Exception:  # noqa: BLE001
                pass
        data = send()
    return extract_text(key, data)


def models(key: str, api_url: str, *, api_key: str = "",
           timeout: float = 5) -> tuple[list[str], str]:
    """列模型。返回 (模型名列表, 探活说明)。失败抛 ValueError。"""
    key = normalize(key)
    url = models_url(key, api_url)
    heads = auth_headers(key, api_key)
    ok, detail = net.probe(url, timeout=float(timeout), headers=heads)
    if not ok:
        raise ValueError(f"{url} 连不上：{detail}")
    data = net.get_json(url, timeout=float(timeout), headers=heads)
    if not isinstance(data, dict):
        raise ValueError(f"{url} 没返回 JSON 对象（鉴权失败时常见）")
    return extract_models(key, data), detail
