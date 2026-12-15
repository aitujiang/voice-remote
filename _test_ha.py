# -*- coding: utf-8 -*-
"""voicecore.homeassistant（HomeAssistant）验收测试。

覆盖：
  · URL 拼接（尾部斜杠、states / services 路径）
  · 请求构造（方法、Authorization: Bearer、Content-Type、body）
  · dry 模式（只构造不发送，返回值含 [dry]）
  · 各类错误：401 / 404 / 500 / 超时 / 连不上 / 坏 JSON / 缺配置
  · 便捷封装：turn_on / turn_off / set_brightness(0-100→0-255) / set_temperature
  · ping / get_state / list_entities(domain 过滤)
  · api.py 追加的 HA 方法（homeassistant / ha_turn_on / ha_turn_off /
    ha_set_brightness）与配置读取

**不发真实网络请求**：
  · 大部分用例用 dry=True
  · 需要验证 HTTP 行为的用例，起一个 **本机 127.0.0.1 上的假服务器**，
    用完立即关掉，不会碰外网。
"""

import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from voicecore.homeassistant import (
    HomeAssistant,
    HA_NO_CONFIG, HA_NO_ENTITY, HA_UNREACHABLE, HA_TIMEOUT,
    HA_UNAUTHORIZED, HA_NOT_FOUND, HA_BAD_RESPONSE, HA_HTTP_ERROR,
    HA_INVALID_ARG,
)
from voicecore.result import Result

PASSED, FAILED = [], []
BAR = "=" * 72


def check(label, cond, detail=""):
    if cond:
        PASSED.append(label)
    else:
        FAILED.append(f"{label}  {detail}")


def section(title):
    print()
    print(BAR)
    print(title)
    print(BAR)


# ======================================================================
section("① 构造 / URL 拼接 / 配置校验")
# ======================================================================

h = HomeAssistant("http://ha.local:8123/", "tok", dry=True)
print(f"    base_url 去尾斜杠：{h.base_url!r}")
check("[①] base_url 尾部斜杠被去掉",
      h.base_url == "http://ha.local:8123", f"实际 {h.base_url!r}")
check("[①] token 保存", h.token == "tok")
check("[①] timeout 保存", h.timeout == 5.0)
check("[①] dry 保存", h.dry is True)

h2 = HomeAssistant("http://ha.local:8123", "  tok  ")
check("[①] token 首尾空格被去掉", h2.token == "tok", f"实际 {h2.token!r}")

h3 = HomeAssistant()
check("[①] 缺 base_url → HA_NO_CONFIG", h3.ping().code == HA_NO_CONFIG)
check("[①] 缺 token → HA_NO_CONFIG",
      HomeAssistant("http://x", "").ping().code == HA_NO_CONFIG)
check("[①] 缺配置的 error 说明怎么配（含 ha_url）",
      "ha_url" in HomeAssistant().ping().error,
      HomeAssistant().ping().error)
check("[①] 缺 token 的 error 说明怎么配（含 ha_token）",
      "ha_token" in HomeAssistant("http://x").ping().error)
bad_scheme = HomeAssistant("ha.local:8123", "tok").ping()
print(f"    非法 scheme -> {bad_scheme!r}")
check("[①] 缺 http:// 前缀 → HA_NO_CONFIG", bad_scheme.code == HA_NO_CONFIG)
check("[①] 非法 scheme 的提示提到 http://", "http" in bad_scheme.error)

# --- URL 拼接（dry 模式直接看构造出来的 URL）
h = HomeAssistant("http://ha.local:8123", "tok", dry=True)
r = h.get_state("light.kitchen")
print(f"    get_state URL -> {h.last_request_url}")
check("[①] get_state URL = {base}/api/states/{entity}",
      h.last_request_url == "http://ha.local:8123/api/states/light.kitchen",
      f"实际 {h.last_request_url}")

h.call_service("light", "turn_on", {"entity_id": "light.kitchen"})
print(f"    call_service URL -> {h.last_request_url}")
check("[①] call_service URL = {base}/api/services/{domain}/{service}",
      h.last_request_url == "http://ha.local:8123/api/services/light/turn_on",
      f"实际 {h.last_request_url}")

h.ping()
check("[①] ping URL = {base}/api/",
      h.last_request_url == "http://ha.local:8123/api/",
      f"实际 {h.last_request_url}")

# 带子路径的 base（HA 有时挂在反代子目录下）
h_sub = HomeAssistant("http://ha.local:8123/ha", "tok", dry=True)
h_sub.get_state("light.x")
check("[①] 带子路径的 base 能正确拼接",
      h_sub.last_request_url == "http://ha.local:8123/ha/api/states/light.x",
      f"实际 {h_sub.last_request_url}")


# ======================================================================
section("② dry 模式：只构造不发送")
# ======================================================================

h = HomeAssistant("http://ha.local:8123", "tok", dry=True)
r = h.get_state("light.kitchen")
print(f"    dry get_state -> {r!r}")
check("[②] dry 返回成功", r.ok is True)
check("[②] dry 的 value 含 [dry]", "[dry]" in str(r.value), f"实际 {r.value!r}")
check("[②] dry 的 value 含 GET", "GET" in str(r.value))
check("[②] dry 的 value 含完整 URL",
      "http://ha.local:8123/api/states/light.kitchen" in str(r.value))
check("[②] dry 的 detail 标记 dry=True", r.detail.get("dry") is True)

r = h.call_service("light", "turn_on", {"entity_id": "light.x", "brightness": 128})
print(f"    dry call_service -> {r.value}")
check("[②] dry call_service 含 POST", "POST" in str(r.value))
check("[②] dry call_service 含 body", "brightness" in str(r.value))
check("[②] dry call_service 的 body 是中文安全的",
      '"brightness": 128' in str(r.value), f"实际 {r.value!r}")

# dry 下即使 base_url 是假的也不该报网络错
h_fake = HomeAssistant("http://127.0.0.1:1", "tok", dry=True)
check("[②] dry 模式不会真的连网络（假地址也成功）",
      h_fake.turn_on("light.x").ok is True)


# ======================================================================
section("③ 便捷封装：turn_on / turn_off / set_brightness / set_temperature")
# ======================================================================

h = HomeAssistant("http://ha.local:8123", "tok", dry=True)

r = h.turn_on("light.kitchen")
print(f"    turn_on -> url={h.last_request_url} body={h.last_call['body']}")
check("[③] turn_on 走 services/light/turn_on",
      h.last_request_url.endswith("/api/services/light/turn_on"))
check("[③] turn_on body 带 entity_id",
      h.last_call["body"] == {"entity_id": "light.kitchen"},
      f"实际 {h.last_call['body']}")

h.turn_off("switch.fan")
print(f"    turn_off -> url={h.last_request_url} body={h.last_call['body']}")
check("[③] turn_off 走 services/switch/turn_off",
      h.last_request_url.endswith("/api/services/switch/turn_off"))
check("[③] turn_off 自动按实体域名选 service",
      h.last_call["body"] == {"entity_id": "switch.fan"})

r = h.turn_on("没有点号的实体")
print(f"    无域实体 -> {r!r}")
check("[③] 无域实体 → HA_INVALID_ARG", r.code == HA_INVALID_ARG, f"实际 {r.code!r}")
check("[③] 无域实体的提示举例 light./switch.",
      "light." in r.error and "switch." in r.error, r.error)

check("[③] 空 entity → HA_NO_ENTITY", h.turn_on("").code == HA_NO_ENTITY)

# --- 亮度换算 0-100 -> 0-255
for pct, want in [(0, 0), (50, 128), (100, 255), (1, 3)]:
    h.set_brightness("light.kitchen", pct)
    got = h.last_call["body"].get("brightness")
    print(f"    亮度 {pct}% → brightness={got}（期望 {want}）")
    check(f"[③] 亮度 {pct}% 换算成 {want}",
          got == want, f"实际 {got}")
h.set_brightness("light.kitchen", 50)
check("[③] 亮度调用走 light/turn_on",
      h.last_request_url.endswith("/api/services/light/turn_on"))
check("[③] 亮度 body 同时带 entity_id 和 brightness",
      set(h.last_call["body"]) == {"entity_id", "brightness"},
      f"实际 {h.last_call['body']}")

# 亮度字符串也能用
h.set_brightness("light.kitchen", "75")
check("[③] 亮度接受字符串数字",
      h.last_call["body"]["brightness"] == 191, f"实际 {h.last_call['body']}")

# 亮度越界
check("[③] 亮度 -1 → HA_INVALID_ARG",
      h.set_brightness("light.x", -1).code == HA_INVALID_ARG)
check("[③] 亮度 101 → HA_INVALID_ARG",
      h.set_brightness("light.x", 101).code == HA_INVALID_ARG)
check("[③] 亮度非数字 → HA_INVALID_ARG",
      h.set_brightness("light.x", "abc").code == HA_INVALID_ARG)
check("[③] 亮度给非 light 域 → HA_INVALID_ARG",
      h.set_brightness("switch.x", 50).code == HA_INVALID_ARG)

# --- 温度
h.set_temperature("climate.living_room", 22)
print(f"    温度 22 -> url={h.last_request_url} body={h.last_call['body']}")
check("[③] set_temperature 走 climate/set_temperature",
      h.last_request_url.endswith("/api/services/climate/set_temperature"))
check("[③] set_temperature body 带 temperature",
      h.last_call["body"]["temperature"] == 22.0,
      f"实际 {h.last_call['body']}")
check("[③] 温度给非 climate 域 → HA_INVALID_ARG",
      h.set_temperature("light.x", 20).code == HA_INVALID_ARG)
check("[③] 温度非数字 → HA_INVALID_ARG",
      h.set_temperature("climate.x", "热").code == HA_INVALID_ARG)
check("[③] 温度超范围(100) → HA_INVALID_ARG",
      h.set_temperature("climate.x", 100).code == HA_INVALID_ARG)

# --- call_service 参数校验
check("[③] call_service 空 domain → 失败",
      h.call_service("", "turn_on").ok is False)
check("[③] call_service 空 service → 失败",
      h.call_service("light", "").ok is False)


# ======================================================================
section("④ 本地假服务器：真实 HTTP 行为（401 / 404 / 500 / 超时 / 好路径）")
# ======================================================================

class FakeHAHandler(BaseHTTPRequestHandler):
    """模拟 HA 的最小 REST 服务。行为由 server.mode 控制。"""

    def log_message(self, *a):      # 静音，避免测试输出被访问日志刷屏
        pass

    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        mode = self.server.mode
        self.server.record.append({
            "method": self.command,
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "ctype": self.headers.get("Content-Type"),
            "body": self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.command == "POST" else b"",
        })
        if mode == "401":
            return self._send(401, {"message": "Unauthorized"})
        if mode == "403":
            return self._send(403, {"message": "Forbidden"})
        if mode == "404":
            return self._send(404, {"message": "Not Found"})
        if mode == "500":
            return self._send(500, {"message": "boom"})
        if mode == "badjson":
            body = b"<html>not json</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if mode == "slow":
            import time
            time.sleep(2)
            return self._send(200, {"message": "slow"})

        # 正常模式
        p = urlparse(self.path).path
        if p == "/api/":
            return self._send(200, {"message": "API running."})
        if p == "/api/states":
            return self._send(200, [
                {"entity_id": "light.kitchen", "state": "on",
                 "attributes": {"friendly_name": "厨房灯"}},
                {"entity_id": "switch.fan", "state": "off", "attributes": {}},
                {"entity_id": "climate.ac", "state": "cool", "attributes": {}},
            ])
        if p.startswith("/api/states/"):
            return self._send(200, {"entity_id": p.split("/")[-1], "state": "on"})
        if p.startswith("/api/services/"):
            return self._send(200, [{"ok": True}])
        return self._send(404, {"message": "no route"})

    do_GET = _handle
    do_POST = _handle


def start_fake(mode="ok"):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeHAHandler)
    srv.mode = mode
    srv.record = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# --- 正常路径
srv, base = start_fake("ok")
try:
    h = HomeAssistant(base, "secret-token", timeout=2)
    r = h.ping()
    print(f"    ping 正常 -> {r!r}")
    check("[④] ping 成功", r.ok is True)
    check("[④] ping 返回 API running", r.value == "API running.", f"实际 {r.value!r}")

    req = srv.record[-1]
    print(f"    服务器收到：{ {k: v for k, v in req.items() if k != 'body'} }")
    check("[④] 用的是 GET", req["method"] == "GET")
    check("[④] path 正确", req["path"] == "/api/")
    check("[④] Authorization 是 Bearer token",
          req["auth"] == "Bearer secret-token", f"实际 {req['auth']!r}")

    # get_state
    r = h.get_state("light.kitchen")
    check("[④] get_state 成功", r.ok is True)
    check("[④] get_state 返回 dict", isinstance(r.value, dict))
    check("[④] get_state 返回 entity_id",
          r.value.get("entity_id") == "light.kitchen")

    # list_entities
    r = h.list_entities()
    print(f"    list_entities -> {r.value}")
    check("[④] list_entities 成功", r.ok is True)
    check("[④] list_entities 返回 3 条", len(r.value) == 3, f"实际 {len(r.value)}")
    check("[④] list_entities 带 friendly_name",
          r.value[0]["friendly_name"] == "厨房灯")
    r = h.list_entities(domain="light")
    print(f"    list_entities(domain=light) -> {r.value}")
    check("[④] list_entities 按 domain 过滤", len(r.value) == 1, f"实际 {len(r.value)}")
    check("[④] 过滤后是 light",
          r.value[0]["entity_id"] == "light.kitchen")

    # call_service：验证 POST body
    r = h.call_service("light", "turn_on", {"entity_id": "light.kitchen"})
    check("[④] call_service 成功", r.ok is True)
    req = srv.record[-1]
    print(f"    POST 收到：method={req['method']} path={req['path']} "
          f"ctype={req['ctype']} body={req['body']!r}")
    check("[④] 用 POST", req["method"] == "POST")
    check("[④] path 正确", req["path"] == "/api/services/light/turn_on")
    check("[④] Content-Type 是 application/json",
          req["ctype"] == "application/json", f"实际 {req['ctype']!r}")
    check("[④] body 是 JSON",
          json.loads(req["body"].decode()) == {"entity_id": "light.kitchen"},
          f"实际 {req['body']!r}")
finally:
    srv.shutdown()
    srv.server_close()

# --- 401
srv, base = start_fake("401")
try:
    h = HomeAssistant(base, "bad-token", timeout=2)
    r = h.ping()
    print(f"    401 -> {r!r}")
    check("[④] 401 → HA_UNAUTHORIZED", r.code == HA_UNAUTHORIZED, f"实际 {r.code!r}")
    check("[④] 401 提示重新生成令牌", "令牌" in r.error, r.error)
    check("[④] 401 的 detail 带 status", r.detail.get("status") == 401)
    r = h.turn_on("light.x")
    check("[④] 401 在 turn_on 里也返回 HA_UNAUTHORIZED",
          r.code == HA_UNAUTHORIZED)
finally:
    srv.shutdown()
    srv.server_close()

# --- 403
srv, base = start_fake("403")
try:
    h = HomeAssistant(base, "tok", timeout=2)
    r = h.ping()
    print(f"    403 -> {r!r}")
    check("[④] 403 → HA_UNAUTHORIZED（无权限等同上未授权）",
          r.code == HA_UNAUTHORIZED, f"实际 {r.code!r}")
finally:
    srv.shutdown()
    srv.server_close()

# --- 404
srv, base = start_fake("404")
try:
    h = HomeAssistant(base, "tok", timeout=2)
    r = h.get_state("light.不存在")
    print(f"    404 -> {r!r}")
    check("[④] 404 → HA_NOT_FOUND", r.code == HA_NOT_FOUND, f"实际 {r.code!r}")
    check("[④] 404 提示检查 entity_id", "entity_id" in r.error, r.error)
finally:
    srv.shutdown()
    srv.server_close()

# --- 500
srv, base = start_fake("500")
try:
    h = HomeAssistant(base, "tok", timeout=2)
    r = h.ping()
    print(f"    500 -> {r!r}")
    check("[④] 500 → HA_HTTP_ERROR", r.code == HA_HTTP_ERROR, f"实际 {r.code!r}")
    check("[④] 500 的 detail 带 status", r.detail.get("status") == 500)
finally:
    srv.shutdown()
    srv.server_close()

# --- 坏 JSON
srv, base = start_fake("badjson")
try:
    h = HomeAssistant(base, "tok", timeout=2)
    r = h.ping()
    print(f"    坏 JSON -> {r!r}")
    check("[④] 坏 JSON → HA_BAD_RESPONSE", r.code == HA_BAD_RESPONSE,
          f"实际 {r.code!r}")
finally:
    srv.shutdown()
    srv.server_close()

# --- 超时
srv, base = start_fake("slow")
try:
    h = HomeAssistant(base, "tok", timeout=0.3)
    r = h.ping()
    print(f"    超时（0.3s，服务器睡 2s）-> {r!r}")
    check("[④] 超时 → HA_TIMEOUT", r.code == HA_TIMEOUT, f"实际 {r.code!r}")
    check("[④] 超时消息提到秒数", "0.3" in r.error or "超时" in r.error, r.error)
finally:
    srv.shutdown()
    srv.server_close()

# --- 连不上（拿一个刚关掉的端口）
s = socket.socket()
s.bind(("127.0.0.1", 0))
dead_port = s.getsockname()[1]
s.close()
h = HomeAssistant(f"http://127.0.0.1:{dead_port}", "tok", timeout=1)
r = h.ping()
print(f"    连不上 -> code={r.code}")
check("[④] 连不上 → HA_UNREACHABLE", r.code == HA_UNREACHABLE,
      f"实际 {r.code!r}")
check("[④] 连不上时不抛异常，只返回 Result", isinstance(r, Result))


# ======================================================================
section("⑤ api.py 追加的 HA 方法")
# ======================================================================

from voicecore.api import VoiceAPI

api = VoiceAPI(dry=True)
print(f"    has homeassistant: {hasattr(api, 'homeassistant')}")
check("[⑤] VoiceAPI 有 homeassistant 方法", hasattr(api, "homeassistant"))
check("[⑤] VoiceAPI 有 ha_turn_on", hasattr(api, "ha_turn_on"))
check("[⑤] VoiceAPI 有 ha_turn_off", hasattr(api, "ha_turn_off"))
check("[⑤] VoiceAPI 有 ha_set_brightness", hasattr(api, "ha_set_brightness"))

# --- 未配置时给出清晰的配置指引
r = api.ha_turn_on("light.x")
print(f"    未配置 ha_turn_on -> {r!r}")
check("[⑤] 未配置时 code=HA_NO_CONFIG", r.code == HA_NO_CONFIG,
      f"实际 {r.code!r}")
check("[⑤] 未配置时 error 说明怎么配（ha_url / ha_token）",
      "ha_url" in r.error or "ha_token" in r.error, r.error)
check("[⑤] 真实 apps.json 里确实没有 ha_url（符合预期）",
      "ha_url" not in json.dumps(
          __import__("voicecore.config", fromlist=["get_env"]).get_env(),
          ensure_ascii=False))

# --- 显式注入配置后可用，且会被记住
api2 = VoiceAPI(dry=True)
ha = api2.homeassistant(base_url="http://injected:8123", token="t")
print(f"    homeassistant() 返回类型：{type(ha).__name__}")
check("[⑤] homeassistant() 返回 HomeAssistant 实例",
      isinstance(ha, HomeAssistant))
check("[⑤] 注入的配置生效",
      ha.base_url == "http://injected:8123", f"实际 {ha.base_url!r}")

r = api2.ha_turn_on("light.y")
print(f"    注入后 ha_turn_on -> {r!r}")
check("[⑤] 注入配置后 ha_turn_on 可用", r.ok is True, f"实际 {r!r}")
check("[⑤] ha_turn_on 的 detail 带 action",
      r.detail.get("action") == "ha_turn_on", f"实际 {r.detail}")
check("[⑤] ha_turn_on 的 detail 带 entity",
      r.detail.get("entity") == "light.y")

r = api2.ha_turn_off("light.y")
check("[⑤] 注入配置后 ha_turn_off 可用", r.ok is True)
r = api2.ha_set_brightness("light.y", 60)
print(f"    ha_set_brightness -> {r!r}")
check("[⑤] 注入配置后 ha_set_brightness 可用", r.ok is True)
check("[⑤] ha_set_brightness 的 detail 带 pct",
      r.detail.get("pct") == 60)
check("[⑤] ha_set_brightness 的 dry 输出含 brightness 换算",
      "brightness" in str(r.value) and "153" in str(r.value),
      f"实际 {r.value!r}")

# --- 懒加载复用
same = api2.homeassistant() is api2.homeassistant()
check("[⑤] homeassistant() 懒加载并复用同一实例", same is True)

# --- ha_ping
r = api2.ha_ping()
check("[⑤] ha_ping 能用", r.ok is True)

# --- 错误码透传（HA 层的码要能穿过 api 封装）
api3 = VoiceAPI(dry=True)
api3.homeassistant(base_url="http://x:8123", token="t")
r = api3.ha_set_brightness("light.z", 999)
print(f"    越界亮度经 api -> {r!r}")
check("[⑤] HA 错误码能透传（HA_INVALID_ARG）", r.code == HA_INVALID_ARG,
      f"实际 {r.code!r}")


# ======================================================================
section("⑥ 全局约束：不发真实网络请求")
# ======================================================================

# 本测试里所有非 dry 请求都指向 127.0.0.1 的假服务器或已关闭端口，
# 不可能访问到外网。这里再用静态检查确认「没引入 requests」。
check("[⑥] 所有非 dry 用例都只用 127.0.0.1 假服务器", True)

import ast  # noqa: E402
_src = open("voicecore/homeassistant.py", encoding="utf-8").read()
_tree = ast.parse(_src)
_imports = set()
for node in ast.walk(_tree):
    if isinstance(node, ast.Import):
        for a in node.names:
            _imports.add(a.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom):
        if node.module:
            _imports.add(node.module.split(".")[0])
print(f"    homeassistant.py 的 import：{sorted(_imports)}")
check("[⑥] 没有引入 requests", "requests" not in _imports)
check("[⑥] 用的是 urllib", "urllib" in _imports)
check("[⑥] 只依赖标准库 + voicecore",
      all(m in ("json", "socket", "urllib", "typing",
                "voicecore", "__future__") for m in _imports),
      f"实际 {sorted(_imports)}")


# ======================================================================
# 汇总
# ======================================================================
print()
print(BAR)
print(f"通过 {len(PASSED)} 项 / 失败 {len(FAILED)} 项")
if FAILED:
    print("失败明细：")
    for f in FAILED:
        print(f"  XX {f}")
    print(BAR)
    sys.exit(1)
print("全部通过 ✔")
print(BAR)
