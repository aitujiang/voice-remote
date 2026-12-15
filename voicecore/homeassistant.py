# -*- coding: utf-8 -*-
"""voicecore.homeassistant —— Home Assistant REST API 客户端

===============================================================================
这是干什么的
===============================================================================

语音助手能控制这台电脑（开程序、调音量、按键）。Home Assistant（HA）
让同一套语言也能控制**全屋设备**：开灯、调亮度、开空调。

    「把客厅灯打开」→ api.ha_turn_on("light.living_room")
                   → HA REST API → 灯亮了

===============================================================================
只依赖标准库
===============================================================================

项目里没装 requests，也不该为了一个 HTTP 客户端引入新依赖。
`urllib.request` 够用，而且它的异常层次（HTTPError / URLError）
正好能区分出「服务端回了错误状态」和「根本没连上」这两类失败。

===============================================================================
错误码
===============================================================================

全部定义在本模块（没改 voicecore/result.py，那是别的模块的表）：

  HA_NO_CONFIG        base_url 或 token 没配
  HA_NO_ENTITY        entity_id 为空
  HA_UNREACHABLE      连接失败 / DNS 解析不了 / 拒绝连接
  HA_TIMEOUT          超时
  HA_UNAUTHORIZED     401：token 无效或过期
  HA_NOT_FOUND        404：实体/服务不存在
  HA_BAD_RESPONSE     返回的不是预期格式（比如 JSON 解析失败）
  HA_HTTP_ERROR       其它 4xx/5xx
  HA_INVALID_ARG      参数不合法（亮度不在 0-100 等）

===============================================================================
dry 模式
===============================================================================

dry=True 时**只构造请求不发送**，返回 Result.success("[dry] GET ...")。
这是唯一能保证「测试不会碰真设备」的开关——测试里必须用它，
因为一个真发出来的 turn_on 会真的开灯。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any, Dict, Optional
from urllib.parse import quote, urlparse

from voicecore.result import Result

__all__ = [
    "HomeAssistant",
    "HA_NO_CONFIG",
    "HA_NO_ENTITY",
    "HA_UNREACHABLE",
    "HA_TIMEOUT",
    "HA_UNAUTHORIZED",
    "HA_NOT_FOUND",
    "HA_BAD_RESPONSE",
    "HA_HTTP_ERROR",
    "HA_INVALID_ARG",
]

# ================================================================ 错误码

HA_NO_CONFIG = "HA_NO_CONFIG"
HA_NO_ENTITY = "HA_NO_ENTITY"
HA_UNREACHABLE = "HA_UNREACHABLE"
HA_TIMEOUT = "HA_TIMEOUT"
HA_UNAUTHORIZED = "HA_UNAUTHORIZED"
HA_NOT_FOUND = "HA_NOT_FOUND"
HA_BAD_RESPONSE = "HA_BAD_RESPONSE"
HA_HTTP_ERROR = "HA_HTTP_ERROR"
HA_INVALID_ARG = "HA_INVALID_ARG"

# HTTP 状态码 → 错误码
_STATUS_CODE_MAP = {
    400: HA_INVALID_ARG,
    401: HA_UNAUTHORIZED,
    403: HA_UNAUTHORIZED,      # token 有效但没权限，对调用方而言等价于「没授权」
    404: HA_NOT_FOUND,
}


def _trim(base_url: str) -> str:
    """去掉末尾斜杠，避免拼出 `http://ha//api/...`。"""
    return (base_url or "").strip().rstrip("/")


def _encode_path(path: str) -> str:
    """把 path 里的非 ASCII 字符百分号编码。

    urllib.request 只接受 ASCII 字符串做 URL，而实体名可能是中文
    （"light.客厅灯"）——不编码会直接抛 UnicodeEncodeError。
    用 quote(..., safe="/") 保留路径分隔符，只编码其余部分。
    """
    return quote(path, safe="/")


def _safe_json(raw: bytes):
    """解析响应体；不是合法 JSON 返回 (None, 说明)。"""
    if not raw:
        return None, "响应为空"
    try:
        return json.loads(raw.decode("utf-8")), ""
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, f"JSON 解析失败：{e}"


# ================================================================ 主类

class HomeAssistant:
    """Home Assistant REST API 的最小客户端。

    参数：
      base_url  如 "http://192.168.1.10:8123"
      token     长期访问令牌（Long-Lived Access Token）
      timeout   单次请求超时（秒）
      dry       演演练模式：只构造请求，不发送
    """

    def __init__(self, base_url: str = "", token: str = "",
                 timeout: float = 5, dry: bool = False):
        self.base_url = _trim(base_url)
        self.token = (token or "").strip()
        self.timeout = float(timeout)
        self.dry = bool(dry)
        # 记录上一次请求的 URL，测试和排错都方便
        self.last_request_url = ""
        self.last_call: Dict[str, Any] = {}

    # ------------------------------------------------------------ 内部

    def _configured(self) -> Optional[Result]:
        """检查配置完整。缺的时候返回一个说清楚「怎么配」的失败结果。"""
        if not self.base_url:
            return Result.fail(
                "没有配置 Home Assistant 地址。在 apps.json 的 _环境 里加："
                '"ha_url": "http://192.168.1.10:8123"', HA_NO_CONFIG)
        if not self.token:
            return Result.fail(
                "没有配置 Home Assistant 令牌。在 apps.json 的 _环境 里加："
                '"ha_token": "<HA 个人资料页生成的长效令牌>"', HA_NO_CONFIG)
        if not (self.base_url.startswith("http://")
                or self.base_url.startswith("https://")):
            return Result.fail(
                f"ha_url 必须以 http:// 或 https:// 开头，当前是 {self.base_url!r}",
                HA_NO_CONFIG)
        return None

    def _request(self, method: str, path: str, body=None, ok_codes=(200,)) -> Result:
        """发一个请求。method 是 GET/POST；path 是 /api/... 开头。

        这是**唯一**真正碰网络的函数，所有高层方法都走这里，
        所以超时/401/404 的处理只需要写一份。
        """
        r = self._configured()
        if r is not None:
            return r

        url = self.base_url + _encode_path(path)
        self.last_request_url = url
        self.last_call = {"method": method, "url": url, "body": body}

        # ---- dry：只构造，不发送 ----
        if self.dry:
            desc = f"[dry] {method} {url}"
            if body is not None:
                desc += f"  body={json.dumps(body, ensure_ascii=False)}"
            return Result.success(desc, method=method, url=url,
                                  body=body, dry=True)

        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                status = getattr(resp, "status", resp.getcode())
        except urllib.error.HTTPError as e:
            # 服务端回了错误状态（401/404/...）
            code = _STATUS_CODE_MAP.get(e.code, HA_HTTP_ERROR)
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:                              # noqa: BLE001
                err_body = ""
            hint = {
                HA_UNAUTHORIZED: "令牌无效或已过期，去 HA 个人资料页重新生成",
                HA_NOT_FOUND: "实体/服务不存在，检查 entity_id 拼写",
            }.get(code, "")
            msg = f"HTTP {e.code}"
            if hint:
                msg += f"：{hint}"
            if err_body:
                msg += f"（{err_body[:200]}）"
            return Result.fail(msg, code, status=e.code, url=url)
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            # 超时在 URLError 的 reason 里是 socket.timeout
            if isinstance(reason, (socket.timeout, TimeoutError)) or \
                    "timed out" in str(reason).lower():
                # Windows 上「连接被拒」也会被报成 timed out，
                # 所以再探一次端口：连不上端口 = 服务没开，不是超时。
                if not self._port_open():
                    return Result.fail(
                        f"连不上 {self.base_url}（端口不通，服务没启动？）",
                        HA_UNREACHABLE, url=url)
                return Result.fail(
                    f"连接超时（{self.timeout}s）：{url}", HA_TIMEOUT, url=url)
            return Result.fail(f"连不上 {url}：{reason}", HA_UNREACHABLE, url=url)
        except socket.timeout:
            if not self._port_open():
                return Result.fail(
                    f"连不上 {self.base_url}（端口不通，服务没启动？）",
                    HA_UNREACHABLE, url=url)
            return Result.fail(f"连接超时（{self.timeout}s）：{url}",
                               HA_TIMEOUT, url=url)
        except Exception as e:                             # noqa: BLE001
            # 兜底：requests 之外的各种奇怪异常（证书、编码…）
            return Result.fail(f"请求失败：{e}", HA_UNREACHABLE, url=url)

        # ---- 处理响应 ----
        if status not in ok_codes and not (200 <= status < 300):
            return Result.fail(f"HTTP {status}", HA_HTTP_ERROR,
                               status=status, url=url)

        parsed, err = _safe_json(raw)
        if err and raw:
            return Result.fail(err, HA_BAD_RESPONSE, status=status, url=url)
        return Result.success(value=parsed, status=status, url=url,
                              method=method, body=body)

    # ------------------------------------------------------------ 基础探测

    def ping(self) -> Result:
        """测连通：GET /api/。

        HA 根路径返回 {"message": "API running."}，能拿到就说明
        地址通、令牌对。
        """
        r = self._request("GET", "/api/", ok_codes=(200,))
        if not r.ok:
            return r
        if r.detail.get("dry"):
            return r
        val = r.value
        if isinstance(val, dict) and val.get("message"):
            return Result.success(value=val["message"], url=r.detail.get("url"))
        return Result.success(value=val, url=r.detail.get("url"))

    def get_state(self, entity_id: str) -> Result:
        """读一个实体的状态。"""
        if not entity_id or not str(entity_id).strip():
            return Result.fail("entity_id 不能为空", HA_NO_ENTITY)
        ent = str(entity_id).strip()
        return self._request("GET", f"/api/states/{ent}")

    def list_entities(self, domain: Optional[str] = None) -> Result:
        """列出所有实体；给 domain 时只返回该域的（如 "light"）。"""
        r = self._request("GET", "/api/states")
        if not r.ok or r.detail.get("dry"):
            return r
        states = r.value
        if not isinstance(states, list):
            return Result.fail("返回格式不是列表", HA_BAD_RESPONSE,
                               url=r.detail.get("url"))
        out = []
        for s in states:
            if not isinstance(s, dict):
                continue
            eid = s.get("entity_id", "")
            if domain and not eid.startswith(f"{domain}."):
                continue
            out.append({"entity_id": eid,
                        "state": s.get("state"),
                        "friendly_name": (s.get("attributes") or {})
                        .get("friendly_name", "")})
        return Result.success(value=out, count=len(out), domain=domain)

    def call_service(self, domain: str, service: str, data=None) -> Result:
        """通用服务调用：POST /api/services/{domain}/{service}。

        data 里的 entity_id 可以是字符串或列表（和 HA 一致）。
        """
        if not domain or not service:
            return Result.fail("domain 和 service 都不能为空",
                               HA_INVALID_ARG, domain=domain, service=service)
        body = dict(data or {})
        return self._request("POST", f"/api/services/{domain}/{service}",
                             body=body)

    # ------------------------------------------------------------ 便捷封装

    def _port_open(self) -> bool:
        """快速探一下 base_url 的端口通不通（用来区分「连不上」和「真超时」）。

        只做 TCP 连接，不发 HTTP；超时压得很短（最多 1 秒），
        避免把一个已经失败请求的耗时再翻倍。
        """
        try:
            u = urlparse(self.base_url)
            host = u.hostname
            if not host:
                return False
            port = u.port or (443 if u.scheme == "https" else 80)
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except Exception:                                  # noqa: BLE001
            return False

    @staticmethod
    def _split_entity(entity: str):
        """把 entity 拆成 (domain, entity_id)。

        接受两种写法：
          "light.living_room"  → ("light", "light.living_room")
          "living_room"        → 无法判断域，返回 (None, "")
        """
        e = str(entity or "").strip()
        if not e:
            return None, ""
        if "." in e:
            return e.split(".", 1)[0], e
        return None, e

    def _service_on_entity(self, service: str, entity: str) -> Result:
        """对某个实体调用服务；entity 不带域时拒绝（无法猜域）。"""
        d, eid = self._split_entity(entity)
        if not eid:
            return Result.fail("entity 不能为空", HA_NO_ENTITY)
        if not d:
            return Result.fail(
                f"实体名要带域，比如 light.{eid} / switch.{eid}", HA_INVALID_ARG,
                entity=entity)
        return self.call_service(d, service, {"entity_id": eid})

    def turn_on(self, entity: str) -> Result:
        """打开一个实体。"""
        return self._service_on_entity("turn_on", entity)

    def turn_off(self, entity: str) -> Result:
        """关闭一个实体。"""
        return self._service_on_entity("turn_off", entity)

    def set_brightness(self, entity: str, pct) -> Result:
        """设亮度（0-100）。只对 light 域有意义。"""
        d, eid = self._split_entity(entity)
        if not eid:
            return Result.fail("entity 不能为空", HA_NO_ENTITY)
        if not d:
            return Result.fail(f"实体名要带域，比如 light.{eid}", HA_INVALID_ARG,
                               entity=entity)
        if d != "light":
            return Result.fail(f"亮度只对 light 域有效，当前是 {d}",
                               HA_INVALID_ARG, entity=entity)
        try:
            p = int(round(float(pct)))
        except (TypeError, ValueError):
            return Result.fail(f"亮度必须是数字，收到 {pct!r}",
                               HA_INVALID_ARG, entity=entity)
        if p < 0:
            return Result.fail(f"亮度不能小于 0（收到 {p}）", HA_INVALID_ARG,
                               entity=entity)
        if p > 100:
            return Result.fail(f"亮度不能大于 100（收到 {p}）", HA_INVALID_ARG,
                               entity=entity)
        # HA 的亮度是 0-255，这里做一次换算
        bri = int(round(p * 255 / 100))
        return self.call_service("light", "turn_on",
                                 {"entity_id": eid, "brightness": bri})

    def set_temperature(self, entity: str, celsius) -> Result:
        """设目标温度（摄氏度）。只对 climate 域有意义。"""
        d, eid = self._split_entity(entity)
        if not eid:
            return Result.fail("entity 不能为空", HA_NO_ENTITY)
        if not d:
            return Result.fail(f"实体名要带域，比如 climate.{eid}", HA_INVALID_ARG,
                               entity=entity)
        if d != "climate":
            return Result.fail(f"温度只对 climate 域有效，当前是 {d}",
                               HA_INVALID_ARG, entity=entity)
        try:
            t = float(celsius)
        except (TypeError, ValueError):
            return Result.fail(f"温度必须是数字，收到 {celsius!r}",
                               HA_INVALID_ARG, entity=entity)
        if not (-50 <= t <= 60):
            return Result.fail(f"温度超出合理范围（-50~60℃），收到 {t}",
                               HA_INVALID_ARG, entity=entity)
        return self.call_service("climate", "set_temperature",
                                 {"entity_id": eid, "temperature": t})
