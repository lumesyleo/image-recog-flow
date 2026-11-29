"""HTTP 服务：只用标准库。

为什么不用 FastAPI/Flask：这个框架的价值之一是「拖进任何项目就能跑」。一旦引入 Web
框架，就会和项目自己的依赖版本打架——原项目就吃过 `uv run` 按 .python-version 重建
环境、把 venv 删了的亏。标准库没有这个问题，代价是手写路由和 multipart。

multipart 也没写：上传走 `PUT /api/upload?name=xxx` + 原始 body。浏览器 fetch 可以直接
把一个 File 当 body 发，省掉边界解析那一坨，两边都少三十行。

协议一共六个端点：
    GET  /api/state?v=&log=     增量拉视图与日志
    POST /api/run               执行动作或启动任务
    POST /api/control           取消 / 强制停止
    PUT  /api/upload?name=      上传文件
    GET  /api/file?path=        下载产物（支持 Range，音频可直接拖进度条）
    GET  /                      静态页面
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .files import mime_of, stem_safe
from .log import get

log = get("server")

MAX_JSON = 4 * 1024 * 1024


def free_port(host: str, start: int, span: int = 30) -> int:
    for port in range(start, start + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    return start


def make_handler(studio):
    web = studio.web_root
    verbose = studio.verbose

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "StudioKit/1.0"

        # ---------- 基础 ----------
        def log_message(self, fmt, *args):  # noqa: A003
            if verbose:
                log.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, code: int, body: bytes = b"", ctype: str = "application/json; charset=utf-8",
                  extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # extra 里可以覆盖默认策略（vendor 里的字体走长缓存），不能两个都发——
            # 两个 Cache-Control 头会被合并成 "no-store, public, …"，no-store 仍然生效
            headers = {"Cache-Control": "no-store"}
            headers.update(extra or {})
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data, code: int = 200) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))

        def _error(self, message: str, code: int = 400) -> None:
            self._json({"error": message}, code)

        def _body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return b""
            if length <= 0:
                return b""
            if length > MAX_JSON:
                raise ValueError("请求体过大")
            return self.rfile.read(length)

        def _json_body(self) -> dict:
            raw = self._body()
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {}

        # ---------- 路由 ----------
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if path == "/api/state":
                    if self.command == "HEAD":
                        # HEAD 不该有副作用：state() 会 take_toasts()，顺手把提示取走。
                        self._send(200, b"")
                        return
                    try:
                        since_v = int(qs.get("v", ["-1"])[0] or -1)
                        since_log = int(qs.get("log", ["0"])[0] or 0)
                        since_c = int(qs.get("c", ["0"])[0] or 0)
                    except ValueError:
                        since_v, since_log, since_c = -1, 0, 0
                    self._json(studio.state(since_v, since_log, since_c))
                elif path == "/api/file":
                    self._serve_file(qs.get("path", [""])[0])
                elif path in ("/", "/index.html"):
                    self._serve_static("index.html")
                else:
                    self._serve_static(path.lstrip("/"))
            except BrokenPipeError:
                pass
            except Exception as exc:  # noqa: BLE001
                log.exception("GET %s 失败", path)
                self._error(f"{type(exc).__name__}：{exc}", 500)

        def do_HEAD(self):  # noqa: N802
            self.do_GET()

        def do_POST(self):  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/api/run":
                    self._json(studio.run_request(self._json_body()))
                elif path == "/api/control":
                    body = self._json_body()
                    op = body.get("op") or "cancel"
                    ok = studio.jobs.cancel(hard=(op == "hard"))
                    if not ok:
                        self._json({"error": "没有正在运行的任务"})
                        return
                    self._json({"ok": True,
                                "toast": {"text": "已请求取消" if op != "hard" else "已强制停止",
                                          "tone": "warn"}})
                else:
                    self._error("未知端点", 404)
            except Exception as exc:  # noqa: BLE001
                log.exception("POST %s 失败", path)
                self._json({"error": f"{type(exc).__name__}：{exc}",
                            "trace": traceback.format_exc(limit=3)}, 500)

        def do_PUT(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/upload":
                self._error("未知端点", 404)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            name = stem_safe(qs.get("name", ["upload.bin"])[0])
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            limit = int(studio.settings.get("max_upload_mb", 512) or 512) * 1024 * 1024
            if length > limit:
                self._error(f"文件超过上限（{length / 1048576:.0f} MB）", 413)
                return
            dest = studio.paths.input / name
            try:
                with open(dest, "wb") as fh:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 256, remaining))
                        if not chunk:
                            break
                        fh.write(chunk)
                        remaining -= len(chunk)
                log.info("已接收上传：%s（%d 字节）", dest, dest.stat().st_size)
                self._json({"path": str(dest), "size": dest.stat().st_size})
            except Exception as exc:  # noqa: BLE001
                log.exception("上传失败")
                self._error(f"写入失败：{exc}", 500)

        # ---------- 静态 ----------
        def _serve_static(self, rel: str) -> None:
            if not rel:
                rel = "index.html"
            target = (web / rel).resolve()
            # 用 is_relative_to 而不是 startswith：后者会把 web2/ 当成 web/ 的子目录
            inside = target == web or target.is_relative_to(web)
            if not inside or not target.is_file():
                self._error("未找到", 404)
                return
            ctype = mime_of(target)
            if target.suffix in (".css",):
                ctype = "text/css; charset=utf-8"
            elif target.suffix in (".js", ".mjs"):
                ctype = "text/javascript; charset=utf-8"
            elif target.suffix in (".html",):
                ctype = "text/html; charset=utf-8"
            # 图标字体 384 KB，每次刷新都重下太浪费；vendor/ 下的东西改不动，给长缓存。
            # 其余文件保持 no-store，改完刷新就能看到效果。
            extra = {"Cache-Control": "public, max-age=604800"} if target.is_relative_to(web / "vendor") else None
            self._send(200, target.read_bytes(), ctype, extra)

        def _serve_file(self, raw: str) -> None:
            if not raw:
                self._error("缺少 path", 400)
                return
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = studio.paths.root / p
            try:
                p = p.resolve()
            except OSError:
                self._error("路径无效", 400)
                return
            if not studio.paths.contains(p) or not p.is_file():
                self._error("不允许访问该路径", 403)
                return
            size = p.stat().st_size
            rng = self.headers.get("Range")
            start, end = 0, size - 1
            partial = False
            if rng and rng.startswith("bytes="):
                raw_range = rng[6:].split(",")[0].strip()
                lo, _, hi = raw_range.partition("-")
                try:
                    if lo:
                        start = int(lo)
                        end = int(hi) if hi else size - 1
                    elif hi:
                        start = max(0, size - int(hi))
                    partial = True
                except ValueError:
                    partial = False
                end = min(end, size - 1)
                if start > end:
                    self._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
                    return
            length = end - start + 1
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", mime_of(p))
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            with open(p, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(1024 * 256, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

    return Handler


class HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 上 SO_REUSEADDR 允许两个进程同时绑同一端口，后起的那个静默抢占一半请求，
    # 表现是「改了代码没生效」。所以只在 POSIX 上用，Windows 靠 free_port 换端口。
    allow_reuse_address = os.name != "nt"


def serve(studio, host: str = "127.0.0.1", port: int = 8090,
          open_browser: bool = True) -> int:
    actual = free_port(host, int(port))
    httpd = HttpServer((host, actual), make_handler(studio))
    url = f"http://{host}:{actual}"
    studio.set_url(url)

    if open_browser:
        def _open():
            time.sleep(0.7)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    print(f"  {studio.app.get('name', 'Studio')}  →  {url}", flush=True)
    print("  按 Ctrl+C 停止。", flush=True)
    log.info("服务已启动：%s", url)

    try:
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        # uvicorn 那类框架会把 SIGINT 重新抛出来；标准库这里直接就是退出信号
        pass
    finally:
        try:
            studio.jobs.shutdown()
            studio.proc.kill_all()
        except Exception:
            log.debug("退出清理失败", exc_info=True)
        httpd.server_close()
        log.info("服务已停止")
        print(f"\n  已停止 {studio.app.get('name', 'Studio')}。", flush=True)
    return 0
