# -*- coding: utf-8 -*-
"""voicecore.ui —— 桌面窗口（pywebview）启动器。

设计要点
--------
1. **窗口加载本地 static/index.html，不是远程地址。**
   远程地址在 HTTPS 自签证书下会被 WebView 拦；本地文件没有证书问题。
   但本地文件里 fetch("/api/...") 是相对路径，file:// 下没有 host，
   所以这里用一个**本地 http 服务**把 static/ 挂起来（见 _StaticServer），
   让页面以 http://127.0.0.1:<port>/ 的身份运行 —— 同源、可 fetch、无证书问题。

   注意：这是**第二个**仅回环的只读静态服务，不碰 lan_voice 的 8765 端口，
   也不暴露 API；页面调 /api/* 时走 CORS 到 8765（同为本机，
   且 lan_voice 对 127.0.0.1 免令牌，见 Handler._auth_ok）。

2. **pywebview 装不上就降级为浏览器打开。**
   降级的判定点要前置到**导入期**，因为 pywebview 在 Windows 上依赖
   WinForms(clr)/WebView2，缺任一都会在 create_window 时才炸，
   那时窗口逻辑已经写了一半。这里先 probe，再分支。

3. **必须能一键退出。** 窗口关闭后要保证静态服务线程和 lan_voice 都不留进程。
"""

from __future__ import annotations

import os
import socket
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__all__ = ["run_ui", "pywebview_available", "LAN_BASE_DEFAULT"]

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# lan_voice 默认端口（HTTPS）。桌面窗口要连它拿数据。
LAN_BASE_DEFAULT = "http://127.0.0.1:8769"   # 纯 HTTP，WebView2 不信任自签证书

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


# ============================================================ 工具


def _find_free_port(preferred: int = 0) -> int:
    """拿一个空闲的回环端口。preferred=0 时由系统分配。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", preferred))
        return s.getsockname()[1]
    finally:
        s.close()


def _lan_reachable(host_port: str, timeout: float = 1.5) -> bool:
    """探测 lan_voice 的 HTTPS 端口是否在监听（不校验证书，只看 TCP）。"""
    try:
        from urllib.parse import urlparse

        u = urlparse(host_port)
        host = u.hostname or "127.0.0.1"
        port = u.port or 8765
    except Exception:                 # noqa: BLE001
        host, port = "127.0.0.1", 8765
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ============================================================ 本地静态服务


class _StaticHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    root = STATIC_DIR

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):
        import posixpath
        from urllib.parse import urlparse

        path = urlparse(self.path).path
        rel = path.lstrip("/") or "index.html"
        rel = posixpath.normpath("/" + rel).lstrip("/")
        if rel.startswith(".."):
            self._send(403, "forbidden")
            return

        ext = os.path.splitext(rel)[1].lower()
        if ext not in _MIME:
            self._send(403, "forbidden type")
            return

        full = os.path.join(self.root, *rel.split("/"))
        real = os.path.realpath(full)
        root_real = os.path.realpath(self.root)
        if not (real == root_real or real.startswith(root_real + os.sep)):
            self._send(403, "forbidden")
            return
        if not os.path.isfile(real):
            self._send(404, "not found")
            return
        try:
            with open(real, "rb") as f:
                data = f.read()
        except OSError:
            self._send(500, "read error")
            return
        self._send(200, data, _MIME[ext])


class _StaticServer:
    """把 static/ 挂到 http://127.0.0.1:<port>/ 的后台线程服务。"""

    def __init__(self, port=0):
        self.port = port or _find_free_port()
        self._httpd = None
        self._thread = None

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/" % self.port

    def start(self):
        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port),
                                          _StaticHandler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="ui-static", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:         # noqa: BLE001
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)


# ============================================================ pywebview 探测


def pywebview_available() -> tuple[bool, str]:
    """返回 (是否可用, 原因)。**导入期探测**，避免窗口写到一半才炸。"""
    try:
        import webview  # noqa: F401
    except ImportError as e:
        return False, "未安装 pywebview（pip install pywebview）：%s" % e
    except Exception as e:            # noqa: BLE001
        return False, "pywebview 导入失败：%s" % e

    # Windows 上还需要 WinForms(clr) —— pythonnet 已随 pywebview 一起装
    try:
        import webview.platforms.winforms  # noqa: F401
    except Exception as e:            # noqa: BLE001
        return False, "pywebview 的 WinForms 后端不可用：%s" % e
    return True, ""


# ============================================================ JS API


class _Bridge:
    """暴露给 JS 的桥接对象：window.pywebview.api.<method>。

    只做**只读信息**和**跳转**，不在这里执行 PC 动作 ——
    执行一律走 HTTP /api/*，这样权限/审计只有一条路径。
    """

    def __init__(self, lan_base: str):
        self.lan_base = lan_base

    def get_lan_base(self) -> str:
        """告诉前端真实的后端地址（前端用它拼 /api/* 的完整 URL）。"""
        return self.lan_base

    def get_info(self) -> dict:
        return {
            "lan_base": self.lan_base,
            "lan_reachable": _lan_reachable(self.lan_base),
            "app": "语音助手",
        }

    def open_external(self, url: str) -> bool:
        """在系统默认浏览器打开（给「在浏览器里打开」按钮用）。"""
        try:
            webbrowser.open(str(url))
            return True
        except Exception:             # noqa: BLE001
            return False


# ============================================================ 降级：浏览器


def _fallback_browser(url: str, reason: str):
    print("=" * 62)
    print("  语音助手 · 桌面窗口不可用，已降级为浏览器模式")
    print("-" * 62)
    print("  原因：%s" % (reason or "未知"))
    print("  地址：%s" % url)
    print("  提示：装好 pywebview 后可用真窗口：")
    print("        .venv\\Scripts\\python.exe -m pip install pywebview")
    print("=" * 62)
    try:
        webbrowser.open(url)
    except Exception as e:            # noqa: BLE001
        print("  自动打开浏览器失败，请手动复制上面的地址：%s" % e)
        return
    # 浏览器模式下没有窗口可等，保持前台存活让用户能 Ctrl+C；
    # 但如果是被 --ui 脚本化调用，立刻返回更友好。
    try:
        input("\n  按回车退出（服务不会停）... ")
    except (EOFError, KeyboardInterrupt):
        pass


# ============================================================ 主入口


def run_ui(port: int = 8765, dev: bool = False):
    """启动 pywebview 桌面窗口，加载 static/index.html。

    参数：
        port   lan_voice 的 HTTPS 端口（默认 8765），窗口里调 /api/* 要用它
        dev    True 时打开开发者工具，并在控制台打印诊断信息

    行为：
        · static/ 不存在 → 明确报错返回
        · pywebview 不可用 → 降级为浏览器打开并提示
        · 否则开 1100x720 的本地窗口

    返回：无（阻塞到窗口关闭）。
    """
    if not os.path.isdir(STATIC_DIR):
        print("找不到 static/ 目录：%s" % STATIC_DIR)
        print("桌面 UI 需要 static/index.html、app.css、app.js")
        return

    lan_base = "http://127.0.0.1:%d" % (int(port) + 4)   # 纯 HTTP 端口
    reachable = _lan_reachable(lan_base)
    if not reachable:
        print("提示：没有检测到 lan_voice 在 %s 上监听。" % lan_base)
        print("      窗口能打开，但状态/指令接口会报错。")
        print("      另开一个窗口运行：python lan_voice.py")
        print()

    ok, reason = pywebview_available()
    if not ok:
        # 降级：直接用系统浏览器打开静态页面（file:// 也能看界面，
        # 只是 fetch /api/* 会因跨源/无 host 失败，属可接受的降级）
        url = "file:///" + os.path.join(STATIC_DIR, "index.html").replace("\\", "/")
        _fallback_browser(url, reason)
        return

    import webview

    srv = _StaticServer().start()
    bridge = _Bridge(lan_base)

    if dev:
        print("[ui] static 服务:", srv.url)
        print("[ui] lan_voice:", lan_base, "(可达)" if reachable else "(不可达)")
        print("[ui] pywebview: 可用")

    window = webview.create_window(
        "语音助手",
        url=srv.url,
        js_api=bridge,
        width=1100,
        height=720,
        min_size=(820, 560),
        background_color="#0d0f12",
        text_select=True,
    )

    try:
        webview.start(debug=bool(dev))
    finally:
        # 无论正常关闭还是异常退出，都要把静态服务线程收掉
        srv.stop()
        if dev:
            print("[ui] 已退出")


def main():
    """允许 `python -m voicecore.ui` 直接启动。"""
    import argparse

    ap = argparse.ArgumentParser(description="语音助手桌面窗口")
    ap.add_argument("--port", type=int, default=8765, help="lan_voice 端口")
    ap.add_argument("--dev", action="store_true", help="开发者模式")
    a = ap.parse_args()
    run_ui(port=a.port, dev=a.dev)


if __name__ == "__main__":
    main()
