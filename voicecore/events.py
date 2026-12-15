# -*- coding: utf-8 -*-
"""voicecore.events —— 事件路由（EventRouter）

===============================================================================
这是干什么的
===============================================================================

自然语言是「主动控制」：人说一句话，助手去猜要干什么。

但很多场景是**被动触发**：设备那边来一个事件，就该精确执行一个动作——
没有歧义，也不需要猜。比如：ESP32 上的一个物理按钮被按下 → 打开记事本。

本模块把「事件 → 动作」的对应关系做成**可配置的数据**（JSON），
于是加一个按钮不需要改代码，只改配置。

    ESP32 btn1  ─┐
    ESP32 btn2  ─┼──> EventRouter ──> api.launch / api.search / api.playbook ...
    phone shake ─┘        (查表)           (精确调用，不走模糊匹配)

===============================================================================
为什么不让 EventRouter 直接 import VoiceAPI
===============================================================================

· 单向依赖：events 只依赖「一个对象」，不依赖它的具体类型。
· 可测试：测试里塞个 mock 进去就能验证「到底调了哪个方法、传了什么参数」，
  不需要真的启动记事本。
· 可替换：将来接别的执行后端（远程、沙箱）只要方法名一致就能用。

这里用的是**鸭子类型**：只要 api 对象上有 `launch` / `search` 这些方法即可。

===============================================================================
绑定格式
===============================================================================

    {
      "bindings": [
        {"source": "esp32", "event": "btn1",
         "action": "launch", "args": {"app": "记事本"}},

        {"source": "esp32", "event": "btn2",
         "action": "search", "args": {"site": "看B站", "query": "周杰伦"}},

        {"source": "phone", "event": "shake",
         "action": "playbook", "args": {"name": "截图"}},

        {"source": "*", "event": "stop",        // 通配：任何来源的 stop
         "action": "stop"},

        {"source": "phone", "event": "long_press",
         "actions": [                          // 一次触发多个动作
           {"action": "notify", "args": {"text": "收到"}},
           {"action": "launch", "args": {"app": "记事本"}}
         ]}
      ]
    }

参数里可以写 ``{payload.xxx}`` 占位符，运行时用事件带的 payload 替换：

    {"action": "search", "args": {"site": "看B站", "query": "{payload.keyword}"}}

→ 收到 payload={"keyword": "稻香"} 时，实际调用 search("看B站", "稻香")。

===============================================================================
匹配优先级
===============================================================================

一次事件可能命中多条绑定。规则（越具体越优先）：

  1. source 精确 + event 精确      （最优先，得分 4）
  2. source 精确 + event 通配      （得分 3）
  3. source 通配 + event 精确      （得分 2）
  4. source 通配 + event 通配      （兜底，得分 1）

只在**最高分那一档**里查找。也就是说：只要有精确匹配，就完全忽略通配，
不会被一个 ``"*"`` 兜底绑定抢走。同档内多条都执行（按配置文件里的顺序）。

===============================================================================
用法
===============================================================================

    from voicecore.events import EventRouter
    from voicecore.api import VoiceAPI

    r = EventRouter(VoiceAPI())
    r.load("events.json")

    r.on_event("esp32", "btn1")                 # -> Result
    r.on_event("phone", "long_press",
               payload={"keyword": "稻香"})      # 占位符会被替换

所有失败都**返回 Result.fail，不抛异常**——事件来自硬件，一旦抛出
会把调用方的循环打断。未配置的动作同样返回失败结果而不是静默成功，
因为「静默失败 = 用户以为成功了」，这是最糟的失败模式。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional

from voicecore.result import Result, E

__all__ = [
    "EventRouter",
    "EVENT_NO_BINDING",
    "EVENT_ACTION_FAILED",
    "EVENT_BAD_BINDING",
    "EVENT_BAD_CONFIG",
    "UNKNOWN_ACTION",
]

# ================================================================ 错误码
# 这几个码没有进 result.ErrorCode（那是别的模块的私有表，本任务禁止改它）。
# 用字符串常量即可：Result.code 只要求「稳定、可比较」，不要求全局注册。

EVENT_NO_BINDING = "EVENT_NO_BINDING"        # 没为这个事件配置动作
EVENT_ACTION_FAILED = "EVENT_ACTION_FAILED"  # 配置了动作，但执行失败
EVENT_BAD_BINDING = "EVENT_BAD_BINDING"      # 单条绑定格式不对
EVENT_BAD_CONFIG = "EVENT_BAD_CONFIG"        # 整个配置文件读不了/不是合法 JSON
UNKNOWN_ACTION = "UNKNOWN_ACTION"            # action 名不在白名单里

# ================================================================ 动作白名单
# 只允许调用这些 api 方法。事件来自网络（ESP32/手机），不能让它变成
# 「任意方法调用」——那样一个被控的 ESP32 就能借语音助手干任何事。
# 这是本模块最重要的一条安全约束。
ACTION_WHITELIST = (
    "launch", "open_url", "search",
    "set_volume", "volume_up", "volume_down", "set_level",
    "press", "click", "type_text", "focus",
    "notify", "stop", "playbook", "run_text",
    # HA 便捷方法（voicecore.api 追加的部分），存在时才有意义
    "ha_turn_on", "ha_turn_off", "ha_set_brightness",
)

# 通配符
WILDCARD = "*"

# 参数名别名：配置里写短的，实际调用时换成 API 的真实参数名。
# 例：{"action": "launch", "args": {"app": "记事本"}} → 调用 launch(app_name="记事本")
ARG_ALIASES = {
    "launch": {"app": "app_name", "name": "app_name"},
    "focus": {"app": "app_name", "name": "app_name"},
    "notify": {"msg": "text", "message": "text"},
    "run_text": {"query": "text"},
    "type_text": {"content": "text"},
    "set_volume": {"level": "value", "pct": "value"},
    "volume_up": {"amount": "step"},
    "volume_down": {"amount": "step"},
    "press": {"key": "keys"},
    "click": {"text": "target"},
    "ha_set_brightness": {"brightness": "pct", "level": "pct"},
}

# {payload.xxx} 占位符
_PAYLOAD_RE = re.compile(r"\{payload\.([A-Za-z_][A-Za-z0-9_]*)\}")


# ================================================================ 工具函数

def _subst(value: Any, payload: Dict[str, Any]) -> Any:
    """把字符串里的 {payload.xxx} 替换掉；非字符串原样返回。

    容错策略（事件路径上宁可少报错也要能跑）：
      · payload 里没有这个键 → 原样保留占位符（便于在 detail 里看出漏传了）
      · 嵌套的 list/dict 递归处理
      · 整个字符串**恰好**是一个占位符时，保留原始类型（数字不会变成 "1"）

    例：value="75", payload={"pct": 75} → 得到 int 75，而不是 "75"，
    这样下游 set_brightness 拿到的就是数字。
    """
    if isinstance(value, str):
        m = _PAYLOAD_RE.fullmatch(value)
        if m:                          # 整串就是占位符 → 返回原类型
            key = m.group(1)
            return payload[key] if key in payload else value
        return _PAYLOAD_RE.sub(
            lambda mm: str(payload.get(mm.group(1), mm.group(0))), value)
    if isinstance(value, dict):
        return {k: _subst(v, payload) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_subst(v, payload) for v in value]
    return value


def _has_unresolved(value: Any) -> bool:
    """检查替换后还有没有没填上的 {payload.x}（给 detail 用，方便排错）。"""
    if isinstance(value, str):
        return bool(_PAYLOAD_RE.search(value))
    if isinstance(value, dict):
        return any(_has_unresolved(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_unresolved(v) for v in value)
    return False


def _norm(x: Any) -> str:
    """source/event 归一化：统一转小写、去首尾空格，避免 "ESP32" 与 "esp32" 不匹配。"""
    return str(x if x is not None else "").strip().lower()


# ================================================================ 主类

class EventRouter:
    """事件 → 动作的查表执行器。

    参数：
      api       拥有 launch/search/playbook/... 方法的对象（通常是 VoiceAPI）
      bindings  可选的初始绑定列表（不传则从空开始）
    """

    def __init__(self, api, bindings: Optional[Iterable[dict]] = None):
        self.api = api
        self._bindings: List[dict] = []
        if bindings:
            self._set_bindings(bindings)
        self.last_error = ""        # 最近一次 load 失败的说明（load 本身返回 Result）

    # ------------------------------------------------------------ 绑定管理

    def _set_bindings(self, raw: Iterable[dict]):
        """校验并规范化一批绑定。非法条目跳过（不让一条坏配置毁掉整个文件）。"""
        out = []
        for i, b in enumerate(raw or []):
            if not isinstance(b, dict):
                continue
            src = _norm(b.get("source"))
            ev = _norm(b.get("event"))
            if not src or not ev:
                continue
            # 单动作 or 多动作，统一成 actions 列表
            actions = []
            if isinstance(b.get("actions"), list):
                for a in b["actions"]:
                    act = self._norm_action(a)
                    if act:
                        actions.append(act)
            elif b.get("action"):
                act = self._norm_action(b)
                if act:
                    actions.append(act)
            if not actions:
                continue
            out.append({"source": src, "event": ev,
                        "actions": actions, "index": i})
        self._bindings = out
        return out

    @staticmethod
    def _norm_action(a: Any) -> Optional[dict]:
        """把一条 action 规范成 {"action": str, "args": dict}；不合法返回 None。"""
        if not isinstance(a, dict):
            return None
        name = str(a.get("action") or "").strip()
        if not name:
            return None
        args = a.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return None
        return {"action": name, "args": dict(args)}

    def load(self, path) -> Result:
        """从 JSON 文件加载绑定。返回 Result（不抛异常）。

        文件格式：{"bindings": [...]}，也接受顶层直接是列表。
        """
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            self.last_error = f"找不到文件：{path}"
            return Result.fail(self.last_error, EVENT_BAD_CONFIG, path=str(path))
        except json.JSONDecodeError as e:
            self.last_error = f"JSON 格式错误：{e}"
            return Result.fail(self.last_error, EVENT_BAD_CONFIG, path=str(path))
        except OSError as e:
            self.last_error = f"读取失败：{e}"
            return Result.fail(self.last_error, EVENT_BAD_CONFIG, path=str(path))

        if isinstance(raw, dict):
            items = raw.get("bindings", [])
        elif isinstance(raw, list):
            items = raw
        else:
            self.last_error = "顶层必须是对象或列表"
            return Result.fail(self.last_error, EVENT_BAD_CONFIG, path=str(path))

        if not isinstance(items, list):
            self.last_error = "bindings 必须是列表"
            return Result.fail(self.last_error, EVENT_BAD_CONFIG, path=str(path))

        before = len(items)
        kept = self._set_bindings(items)
        self.last_error = ""
        return Result.success(value=len(kept),
                              path=str(path),
                              loaded=len(kept),
                              skipped=before - len(kept))

    def save(self, path) -> Result:
        """把当前绑定写回 JSON。返回 Result。"""
        data = {"bindings": [
            {"source": b["source"], "event": b["event"],
             # 单动作保存成单动作写法，多动作保存成 actions 数组，读回来看得懂
             **({"action": b["actions"][0]["action"],
                 "args": b["actions"][0]["args"]}
                if len(b["actions"]) == 1 else
                {"actions": b["actions"]})}
            for b in self._bindings
        ]}
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            return Result.fail(f"写入失败：{e}", EVENT_BAD_CONFIG, path=str(path))
        return Result.success(value=len(self._bindings), path=str(path))

    def add(self, source, event, action, args=None) -> Result:
        """代码里直接加一条绑定（不需要先有文件）。"""
        b = {"source": source, "event": event,
             "action": action, "args": args or {}}
        act = self._norm_action(b)
        if not act or not _norm(source) or not _norm(event):
            return Result.fail("绑定格式不对（source/event/action 都不能为空）",
                               EVENT_BAD_BINDING)
        self._bindings.append({"source": _norm(source), "event": _norm(event),
                               "actions": [act], "index": len(self._bindings)})
        return Result.success(value=len(self._bindings))

    def clear(self):
        self._bindings = []

    def list_bindings(self) -> List[dict]:
        """列出所有绑定（给 /bindings 之类的界面用）。"""
        out = []
        for b in self._bindings:
            out.append({
                "source": b["source"],
                "event": b["event"],
                "actions": [{"action": a["action"], "args": dict(a["args"])}
                            for a in b["actions"]],
            })
        return out

    def __len__(self):
        return len(self._bindings)

    # ------------------------------------------------------------ 匹配

    @staticmethod
    def _score(b: dict, source: str, event: str) -> int:
        """算匹配分：0 = 不匹配；越大越具体。

        分档（见模块文档「匹配优先级」）：
          source 精确 + event 精确  = 4
          source 精确 + event 通配  = 3
          source 通配 + event 精确  = 2
          source 通配 + event 通配  = 1   ← 兜底，必须仍 > 0
        返回值 0 专用于「不匹配」，所以双通配只能给 1，不能给 0。

        整数编码：+1 保底，source 精确再 +2，event 精确再 +1。
        """
        bs, be = b["source"], b["event"]
        s_ok = (bs == WILDCARD) or (bs == source)
        e_ok = (be == WILDCARD) or (be == event)
        if not (s_ok and e_ok):
            return 0
        return 1 + (2 if bs != WILDCARD else 0) + (1 if be != WILDCARD else 0)

    def find(self, source, event) -> List[dict]:
        """返回命中的绑定（只在最高分那一档里挑）。"""
        s, e = _norm(source), _norm(event)
        best, hits = 0, []
        for b in self._bindings:
            sc = self._score(b, s, e)
            if sc <= 0:
                continue
            if sc > best:
                best, hits = sc, [b]
            elif sc == best:
                hits.append(b)
        return hits

    # ------------------------------------------------------------ 执行

    def on_event(self, source, event, payload=None) -> Result:
        """收到一个事件，查表并执行。

        返回：
          成功 → Result.success，value 是各动作结果的列表，detail 里有详情
          没配置 → Result.fail(..., EVENT_NO_BINDING)
          有配置但执行失败 → Result.fail(..., EVENT_ACTION_FAILED)

        **永不抛异常**：事件来自硬件/网络，抛出去会打断调用方的事件循环。
        """
        payload = payload if isinstance(payload, dict) else {}
        src = str(source or "")
        evt = str(event or "")

        hits = self.find(src, evt)
        if not hits:
            return Result.fail(
                f"没有为 {src or '?'}/{evt or '?'} 配置动作",
                EVENT_NO_BINDING, source=src, event=evt)

        results = []
        errors = []
        codes = []
        unresolved = []
        for b in hits:
            for act in b["actions"]:
                r = self._run_action(act, payload, src, evt)
                results.append({"action": act["action"], "ok": r.ok,
                                "value": r.value, "error": r.error,
                                "code": r.code})
                if "unresolved_args" in r.detail:
                    unresolved.append({"action": act["action"],
                                       "args": r.detail["unresolved_args"]})
                if not r.ok:
                    errors.append(f"{act['action']}: {r.error}")
                    if r.code:
                        codes.append(r.code)

        detail = {"source": src, "event": evt, "payload": payload,
                  "matched": len(hits), "results": results}
        if unresolved:
            # 有占位符没替换掉：补进 detail，便于发现「漏传 payload」
            detail["unresolved_args"] = unresolved
        if errors:
            # 失败时尽量透传「更有诊断价值」的码：
            #   · 全是 UNKNOWN_ACTION → 这是配置写错了，直接报这个
            #   · 否则统一 EVENT_ACTION_FAILED（具体码仍可从 results 里翻）
            if codes and all(c == UNKNOWN_ACTION for c in codes):
                code = UNKNOWN_ACTION
            elif len(set(codes)) == 1 and codes[0] != EVENT_ACTION_FAILED:
                code = codes[0]
            else:
                code = EVENT_ACTION_FAILED
            return Result.fail("；".join(errors), code,
                               failed=len(errors), **detail)
        if len(results) == 1:
            # 单动作：直接把值透出来，调用方不用去结果列表里翻
            return Result.success(value=results[0]["value"], **detail)
        return Result.success(value=[r["value"] for r in results], **detail)

    @staticmethod
    def _map_args(name: str, args: dict) -> dict:
        """把配置文件里好写的参数名映射到 API 的真实参数名。

        VoiceAPI 的方法签名是 `launch(app_name)` / `focus(app_name)`，
        但写在 JSON 里时 `{"app": "记事本"}` 显然更自然（也更短）。
        这里做一层别名映射，让两种写法都能工作。

        只做**已知别名**的替换，不猜——没登记的参数名原样传给 api，
        由 TypeError 分支报出清晰的错误。
        """
        alias = ARG_ALIASES.get(name)
        if not alias:
            return args
        out = dict(args)
        for short, real in alias.items():
            if short in out and real not in out:
                out[real] = out.pop(short)
        return out

    def _run_action(self, act: dict, payload: dict, source: str, event: str) -> Result:
        """执行一个动作。所有异常都被吃成 Result.fail。"""
        name = act["action"]
        if name not in ACTION_WHITELIST:
            return Result.fail(
                f"动作「{name}」不在白名单里（可用：{'/'.join(ACTION_WHITELIST)}）",
                UNKNOWN_ACTION, action=name)

        fn = getattr(self.api, name, None)
        if not callable(fn):
            # 白名单里有、但这个 api 没实现（比如接了个精简 mock）
            return Result.fail(f"api 没有实现方法 {name}", UNKNOWN_ACTION,
                               action=name)

        args = _subst(dict(act["args"]), payload)
        args = self._map_args(name, args)
        try:
            r = fn(**args)
        except TypeError as e:
            # 参数对不上（比如缺 app、多了一个键）——这是配置错误，要说清楚
            return Result.fail(f"参数不对：{e}", EVENT_ACTION_FAILED,
                               action=name, args=args)
        except Exception as e:                                  # noqa: BLE001
            # 兜底：任何异常都转成结果，绝不让事件处理崩掉
            return Result.fail(f"执行异常：{e}", EVENT_ACTION_FAILED,
                               action=name, args=args)

        if isinstance(r, Result):
            if _has_unresolved(args):
                # 占位符没替换掉 -> 把这一点补进 detail，便于发现漏传 payload
                return Result(ok=r.ok, value=r.value, error=r.error, code=r.code,
                              detail=dict(r.detail, unresolved_args=args))
            return r

        # 允许 api 返回非 Result（比如精简 mock 返回 True）——宽松接受
        from voicecore.result import from_bool
        return from_bool(r)
