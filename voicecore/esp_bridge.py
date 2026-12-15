# -*- coding: utf-8 -*-
"""voicecore.esp_bridge —— ESP32 / 单片机专用纯 HTTP 接口

===============================================================================
为什么需要它
===============================================================================

主服务（lan_voice.py）用的是 **HTTPS**（wss + 自签证书），因为浏览器的麦克风
（getUserMedia）要求安全上下文。

但 ESP32 / Arduino 这类单片机不同：
  · 不支持 TLS（或要额外几百 KB 内存 + 证书烧录）
  · 更不支持自签证书校验
  · 它们的 HTTP 库（urequests / HTTPClient）默认只认明文 80 端口

所以单独开一个 **纯 HTTP** 端口给它用。

===============================================================================
安全边界（很重要，别当成「反正局域网」就松）
===============================================================================

1. 只绑**局域网 IP**（不是 0.0.0.0），外网进不来。
2. 必须带令牌（?t= 或 X-Token 头）。
3. 动作白名单 —— 只允许这些：
       launch / search / set_volume / volume_up / volume_down
       press / notify / stop / playbook / run_text
   **不含 kill**、不提供任意函数调用。
4. 默认端口 8767（和 HTTPS 的 8765 分开）。

⚠️ 明文 HTTP 意味着同一局域网里的人能嗅探到指令和令牌。
   家里/会议室用没问题，**不要放在公共 WiFi**。

===============================================================================
ESP32 怎么用（MicroPython，最简单的方式）
===============================================================================

    import urequests

    # 方式 1：极简 GET（一行搞定）
    urequests.get("http://192.168.1.3:8767/do?t=voice&do=launch&app=记事本")

    # 方式 2：文字指令
    urequests.get("http://192.168.1.3:8767/do?t=voice&text=搜B站 周杰伦")

    # 方式 3：JSON（和主服务一致）
    urequests.post("http://192.168.1.3:8767/api/call?t=voice",
                   json={"action": "launch", "args": {"app": "记事本"}})

===============================================================================
单独运行
===============================================================================

    python -m voicecore.esp_bridge             # 监听 8767
    python -m voicecore.esp_bridge --port 8080

也可以由 lan_voice.py 启动时一起带起来（见 lan_voice.py 的 main）。
"""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

# 允许通过 HTTP 调用的动作（不含 kill 等破坏性操作）
ALLOWED_ACTIONS = {
    "launch", "search", "set_volume", "volume_up", "volume_down",
    "press", "notify", "stop", "playbook", "run_text", "set_level",
}

# 参数别名：单片机 / 手写 URL 时不会知道 Python 的真实参数名，
# 这里做一层归一化，让 {"app":"记事本"} 和 {"app_name":"记事本"} 都行。
# 也用于 GET 的 query 参数（&app=记事本）。
ARG_ALIASES = {
    "launch": {"app": "app_name", "name": "app_name", "application": "app_name"},
    "search": {"site": "site", "app": "site", "cat": "category",
               "type": "category", "q": "query", "keyword": "query"},
    "notify": {"msg": "text", "message": "text"},
    "press": {"key": "keys", "hotkey": "keys"},
    "click": {"text": "target", "label": "target"},
    "playbook": {"action": "name", "book": "name"},
    "set_level": {"cap": "capability", "name": "capability", "value": "amount"},
    "type_text": {"text": "text"},
}


def _normalize_args(action, args):
    """把外部传的参数名映射成 VoiceAPI 的真实参数名。"""
    if not isinstance(args, dict):
        return {}
    alias = ARG_ALIASES.get(action) or {}
    out = {}
    for k, v in args.items():
        key = str(k)
        out[alias.get(key, key)] = v
    return out

STATE = {
    "token": "voice",
    "api": None,
    "port": 8767,
    "count": 0,
}

_LOCK = threading.RLock()


def _get_api():
    """懒加载 VoiceAPI（单例，避免每次请求都读配置）。"""
    if STATE["api"] is None:
        from voicecore.api import VoiceAPI
        STATE["api"] = VoiceAPI()
    return STATE["api"]


def _get_lan_ip():
    """探测本机局域网 IP。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "127.0.0.1"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------------------------------------------------------- 工具

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self, q):
        """令牌校验：?t= 或 X-Token 头。"""
        tok = (q.get("t") or [""])[0]
        if not tok:
            tok = self.headers.get("X-Token", "")
        return tok == STATE["token"]

    def _result_to_dict(self, r):
        return {
            "ok": bool(r.ok),
            "value": r.value,
            "error": r.error,
            "code": r.code,
            "detail": r.detail if isinstance(r.detail, dict) else {},
        }

    def _do_action(self, action, args):
        """白名单分发。返回 Result。"""
        from voicecore.result import Result, E
        if action not in ALLOWED_ACTIONS:
            return Result.fail(
                f"不允许的动作：{action}", "UNKNOWN_ACTION",
                allowed=sorted(ALLOWED_ACTIONS))
        api = _get_api()
        fn = getattr(api, action, None)
        if fn is None:
            return Result.fail(f"接口未实现：{action}", "UNKNOWN_ACTION")
        args = _normalize_args(action, args)
        try:
            with _LOCK:
                return fn(**args)
        except TypeError as e:
            return Result.fail(f"参数不对：{e}", "BAD_ARGS",
                               action=action, args=args)
        except Exception as e:
            return Result.fail(f"执行异常：{e}", "INTERNAL", action=action)

    # ---------------------------------------------------------- 路由

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        # /api/status 允许不带令牌（方便 ESP32 测连通）
        if path in ("/api/status", "/status", "/ping"):
            if path == "/ping" and not self._auth(q):
                self._send_json(401, {"ok": False, "code": "NO_AUTH"})
                return
            try:
                api = _get_api()
                self._send_json(200, {"ok": True, "value": api.status()})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
            return

        # /do?t=voice&do=launch&app=记事本  或  &text=打开记事本
        if path in ("/do", "/cmd"):
            if not self._auth(q):
                self._send_json(401, {"ok": False, "code": "NO_AUTH",
                                      "error": "令牌不对，加 ?t=你的口令"})
                return
            text = (q.get("text") or q.get("cmd") or [""])[0]
            if text:
                r = self._do_action("run_text", {"text": unquote(text)})
            else:
                action = (q.get("do") or q.get("action") or [""])[0]
                if not action:
                    self._send_json(400, {"ok": False, "code": "BAD_ARGS",
                                          "error": "缺 do= 或 text= 参数",
                                          "allowed": sorted(ALLOWED_ACTIONS)})
                    return
                # 其余 query 参数都当作 args（去掉 t/do/action）
                args = {}
                for k, v in q.items():
                    if k in ("t", "do", "action"):
                        continue
                    args[k] = v[0] if len(v) == 1 else v
                r = self._do_action(action, args)
            with _LOCK:
                STATE["count"] += 1
            self._send_json(200 if r.ok else 400, self._result_to_dict(r))
            return

        self._send_json(404, {"ok": False, "code": "NOT_FOUND"})

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        if not self._auth(q):
            self._send_json(401, {"ok": False, "code": "NO_AUTH",
                                  "error": "令牌不对，加 ?t=你的口令"})
            return

        try:
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
            body = json.loads(raw) if raw.strip() else {}
        except Exception as e:
            self._send_json(400, {"ok": False, "code": "BAD_JSON", "error": str(e)})
            return

        if path in ("/api/call", "/do", "/cmd"):
            action = body.get("action") or body.get("do") or ""
            args = body.get("args") or {}
            if not isinstance(args, dict):
                self._send_json(400, {"ok": False, "code": "BAD_ARGS"})
                return
            r = self._do_action(action, args)
        elif path in ("/api/text", "/text"):
            r = self._do_action("run_text", {"text": body.get("text", "")})
        else:
            self._send_json(404, {"ok": False, "code": "NOT_FOUND"})
            return

        with _LOCK:
            STATE["count"] += 1
        self._send_json(200 if r.ok else 400, self._result_to_dict(r))


def start(token="voice", port=8767, bind_ip=None, daemon=True):
    """启动纯 HTTP 服务。返回 (server, thread)。"""
    STATE["token"] = token or "voice"
    STATE["port"] = port
    ip = bind_ip or _get_lan_ip()

    httpd = ThreadingHTTPServer((ip, port), Handler)
    httpd.daemon_threads = True

    t = threading.Thread(target=httpd.serve_forever,
                         kwargs={"poll_interval": 0.5}, daemon=daemon)
    t.start()
    print(f"  ESP32 接口：http://{ip}:{port}/  （纯 HTTP，令牌 {STATE['token']}）")
    return httpd, t


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8767)
    ap.add_argument("--token", default="voice")
    ap.add_argument("--bind", default=None, help="指定绑定 IP")
    args = ap.parse_args()

    ip = args.bind or _get_lan_ip()
    httpd, _ = start(args.token, args.port, ip, daemon=False)

    print()
    print("=" * 60)
    print("  ESP32 / 单片机 纯 HTTP 接口")
    print("=" * 60)
    print()
    print("  极简调用：")
    print(f"    http://{ip}:{args.port}/do?t={args.token}&do=launch&app=记事本")
    print(f"    http://{ip}:{args.port}/do?t={args.token}&text=搜B站 周杰伦")
    print()
    print("  状态：")
    print(f"    http://{ip}:{args.port}/api/status")
    print()
    print("  ⚠️ 明文 HTTP，仅限局域网友好网络使用")
    print()
    print("  按 Ctrl+C 停止")
    print("=" * 60)
    try:
        while True:
            threading.Event().wait(1)
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
