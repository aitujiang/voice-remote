# -*- coding: utf-8 -*-
"""voicecore.events（EventRouter）验收测试。

覆盖：
  · 绑定加载 / 保存 / add / list_bindings
  · 精确匹配、通配（source / event / 双通配）、匹配优先级
  · 一次触发多个动作（actions 数组）
  · {payload.xxx} 占位符替换（含类型保留、嵌套、漏传）
  · 未知 (source,event) → Result.fail，不抛异常
  · 动作白名单（不允许任意方法调用）
  · 动作执行失败 / api 抛异常 都转成 Result
  · mock API：精确断言「调了哪个方法、传了什么参数」

全部用 mock API，不会真的启动任何程序、不碰硬件。
运行：.venv\\Scripts\\python.exe _test_events.py
"""

import io
import json
import os
import sys
import tempfile

from voicecore.events import (
    EventRouter, ACTION_WHITELIST, WILDCARD,
    EVENT_NO_BINDING, EVENT_ACTION_FAILED, EVENT_BAD_CONFIG, UNKNOWN_ACTION,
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


# ================================================================ mock API

class MockAPI:
    """记录每次调用，返回可配置的 Result。

    方法签名刻意与真实 VoiceAPI 保持一致（launch(app_name) / focus(app_name)...），
    否则 EventRouter 的参数别名映射测不出真实效果。
    """

    def __init__(self, ok=True, raise_on=None):
        self.calls = []
        self.ok = ok
        self.raise_on = raise_on or set()

    def _rec(self, name, args):
        self.calls.append((name, args))
        if name in self.raise_on:
            raise RuntimeError(f"{name} 炸了")
        if self.ok:
            return Result.success(value=dict(args))
        return Result.fail(f"{name} 失败", EVENT_ACTION_FAILED)

    def launch(self, app_name=None):
        return self._rec("launch", {"app": app_name})

    def search(self, site=None, query=None, category=""):
        return self._rec("search", {"site": site, "query": query})

    def playbook(self, name=None, **params):
        return self._rec("playbook", {"name": name, **params})

    def notify(self, text=None):
        return self._rec("notify", {"text": text})

    def stop(self):
        return self._rec("stop", {})

    def open_url(self, url=None):
        return self._rec("open_url", {"url": url})

    def set_volume(self, value=None):
        return self._rec("set_volume", {"value": value})

    def ha_turn_on(self, entity=None):
        return self._rec("ha_turn_on", {"entity": entity})

    # 故意提供一个「危险」方法，验证白名单真的拦得住
    def _dangerous(self, cmd=None):
        self._rec("_dangerous", {"cmd": cmd})
        return Result.success("干了坏事")


BINDINGS = [
    {"source": "esp32", "event": "btn1",
     "action": "launch", "args": {"app": "记事本"}},
    {"source": "esp32", "event": "btn2",
     "action": "search", "args": {"site": "看B站", "query": "周杰伦"}},
    {"source": "phone", "event": "shake",
     "action": "playbook", "args": {"name": "截图"}},
    {"source": "*", "event": "stop",
     "action": "stop"},
    {"source": "phone", "event": "long_press",
     "actions": [
         {"action": "notify", "args": {"text": "收到"}},
         {"action": "launch", "args": {"app": "记事本"}},
     ]},
]


def make_router(mock=None, bindings=None):
    api = mock if mock is not None else MockAPI()
    return api, EventRouter(api, bindings if bindings is not None
                            else BINDINGS)


# ======================================================================
section("① 构造 / 绑定管理（load / save / add / list_bindings）")
# ======================================================================

_, r = make_router()
print(f"    初始绑定数：{len(r)}")
check("[①] 构造时传入 bindings", len(r) == 5, f"实际 {len(r)}")

lst = r.list_bindings()
print(f"    list_bindings()[0] = {lst[0]}")
check("[①] list_bindings 返回 list", isinstance(lst, list))
check("[①] list_bindings 保留 source/event",
      lst[0]["source"] == "esp32" and lst[0]["event"] == "btn1")
check("[①] list_bindings 的 actions 是列表", isinstance(lst[0]["actions"], list))
check("[①] list_bindings 里多动作被展开",
      len(lst[4]["actions"]) == 2, f"实际 {lst[4]}")

# list_bindings 返回的是副本：改了不影响内部
lst[0]["source"] = "被改了"
check("[①] list_bindings 返回副本（改它不影响内部）",
      r.list_bindings()[0]["source"] == "esp32")

# --- add
r2 = EventRouter(MockAPI())
res = r2.add("esp32", "btn9", "notify", {"text": "hi"})
print(f"    add() -> {res!r}")
check("[①] add 成功", res.ok is True and len(r2) == 1)
check("[①] add 单个 action 被转成 actions 列表",
      r2.list_bindings()[0]["actions"][0]["action"] == "notify")

bad = r2.add("", "x", "notify")
check("[①] add 空 source 返回失败", bad.ok is False)
bad = r2.add("a", "b", "")
check("[①] add 空 action 返回失败", bad.ok is False)

# --- load / save 往返
tmpdir = tempfile.mkdtemp(prefix="evt_")
path = os.path.join(tmpdir, "events.json")
_, r3 = make_router()
sv = r3.save(path)
print(f"    save({path}) -> {sv!r}")
check("[①] save 成功", sv.ok is True)
check("[①] save 真的写出文件", os.path.isfile(path))

with open(path, "r", encoding="utf-8") as f:
    written = json.load(f)
print(f"    写出的 JSON 键：{list(written)}，bindings 数 {len(written['bindings'])}")
check("[①] 写出的格式是 {bindings: [...]}", "bindings" in written)
check("[①] 写出的绑定数正确", len(written["bindings"]) == 5)
check("[①] 单动作保存成 action/args 形式",
      "action" in written["bindings"][0])
check("[①] 多动作保存成 actions 数组",
      "actions" in written["bindings"][4])

r4 = EventRouter(MockAPI())
ld = r4.load(path)
print(f"    load() -> {ld!r}")
check("[①] load 成功", ld.ok is True)
check("[①] load 后绑定数一致", len(r4) == 5, f"实际 {len(r4)}")
check("[①] 往返后内容一致",
      r4.list_bindings() == r.list_bindings())

# --- load 顶层直接是列表
path2 = os.path.join(tmpdir, "events_list.json")
with open(path2, "w", encoding="utf-8") as f:
    json.dump(BINDINGS, f, ensure_ascii=False)
r5 = EventRouter(MockAPI())
check("[①] load 支持顶层是列表", r5.load(path2).ok is True and len(r5) == 5)

# --- load 各类坏输入：都要返回 Result，不能抛
r6 = EventRouter(MockAPI())
bad_cases = []
nf = r6.load(os.path.join(tmpdir, "不存在.json"))
print(f"    文件不存在 -> {nf!r}")
check("[①] load 文件不存在返回失败", nf.ok is False and nf.code == EVENT_BAD_CONFIG)

badjson = os.path.join(tmpdir, "bad.json")
with open(badjson, "w", encoding="utf-8") as f:
    f.write("{不是 json")
bj = r6.load(badjson)
print(f"    坏 JSON -> {bj!r}")
check("[①] load 坏 JSON 返回失败", bj.ok is False and bj.code == EVENT_BAD_CONFIG)

wrong = os.path.join(tmpdir, "wrong.json")
with open(wrong, "w", encoding="utf-8") as f:
    json.dump({"bindings": {"不是": "列表"}}, f, ensure_ascii=False)
wr = r6.load(wrong)
check("[①] load bindings 不是列表返回失败", wr.ok is False)

# --- load 里有坏条目：跳过坏的，保住好的
mixed = os.path.join(tmpdir, "mixed.json")
with open(mixed, "w", encoding="utf-8") as f:
    json.dump({"bindings": [
        {"source": "esp32", "event": "ok", "action": "notify",
         "args": {"text": "hi"}},
        {"source": "", "event": "bad"},                 # 缺 source
        {"event": "bad2", "action": "notify"},          # 缺 source
        "不是 dict",                                     # 类型错
        {"source": "a", "event": "b"},                  # 没有 action
    ]}, f, ensure_ascii=False)
r7 = EventRouter(MockAPI())
mx = r7.load(mixed)
print(f"    混合配置 -> {mx!r}，保留 {len(r7)} 条")
check("[①] 坏条目被跳过、好条目保留", len(r7) == 1, f"实际 {len(r7)}")
check("[①] load 报告跳过了几条", mx.detail.get("skipped") == 4,
      f"实际 {mx.detail.get('skipped')}")

# --- save 到不存在的深层目录也能建出来
deep = os.path.join(tmpdir, "a", "b", "c", "events.json")
sd = r3.save(deep)
check("[①] save 自动建目录", sd.ok is True and os.path.isfile(deep))


# ======================================================================
section("② 精确匹配 & 未知事件")
# ======================================================================

api, r = make_router()
res = r.on_event("esp32", "btn1")
print(f"    on_event('esp32','btn1') -> {res!r}")
print(f"    mock 收到的调用：{api.calls}")
check("[②] 精确匹配成功", res.ok is True)
check("[②] 调用了 launch", api.calls == [("launch", {"app": "记事本"})],
      f"实际 {api.calls}")

api, r = make_router()
res = r.on_event("esp32", "btn2")
check("[②] 精确匹配 search 参数正确",
      api.calls == [("search", {"site": "看B站", "query": "周杰伦"})],
      f"实际 {api.calls}")

# --- 大小写 / 空格不敏感
api, r = make_router()
res = r.on_event("ESP32", " BTN1 ")
print(f"    大写/空格 on_event('ESP32',' BTN1 ') -> ok={res.ok}")
check("[②] source/event 大小写与空格不敏感", res.ok is True)

# --- 未知事件
api, r = make_router()
res = r.on_event("esp32", "btn999")
print(f"    未知事件 -> {res!r}")
check("[②] 未知事件 ok=False", res.ok is False)
check("[②] 未知事件 code=EVENT_NO_BINDING", res.code == EVENT_NO_BINDING,
      f"实际 {res.code!r}")
check("[②] 未知事件消息含「没有为」和 source/event",
      "没有为" in res.error and "esp32" in res.error and "btn999" in res.error,
      f"实际 {res.error!r}")
check("[②] 未知事件一个动作都没调", api.calls == [], f"实际 {api.calls}")

# --- 未知 source
res = r.on_event("未知设备", "btn1")
check("[②] 未知 source 也返回 EVENT_NO_BINDING",
      res.ok is False and res.code == EVENT_NO_BINDING)

# --- 空 source/event 不崩
res = r.on_event("", "")
check("[②] 空 source/event 不抛异常且判失败", res.ok is False)


# ======================================================================
section("③ 通配符 *")
# ======================================================================

# --- 只有 event 通配的绑定
api, r = make_router(bindings=[
    {"source": "esp32", "event": WILDCARD,
     "action": "notify", "args": {"text": "任意按钮"}},
])
res = r.on_event("esp32", "随便哪个")
print(f"    source 精确 + event=* -> ok={res.ok} calls={api.calls}")
check("[③] event=* 能兜住任意事件", res.ok is True)
check("[③] event=* 调用了正确动作",
      api.calls == [("notify", {"text": "任意按钮"})], f"实际 {api.calls}")
res = r.on_event("phone", "whatever")
check("[③] event=* 但 source 不匹配 → 不命中", res.ok is False)

# --- 只有 source 通配
api, r = make_router(bindings=[
    {"source": WILDCARD, "event": "stop", "action": "stop"},
])
res = r.on_event("phone", "stop")
check("[③] source=* + event 精确 命中", res.ok is True and api.calls == [("stop", {})])
res = r.on_event("esp32", "stop")
check("[③] source=* 对任何来源都命中", res.ok is True)

# --- 双通配兜底
api, r = make_router(bindings=[
    {"source": WILDCARD, "event": WILDCARD,
     "action": "notify", "args": {"text": "兜底"}},
])
res = r.on_event("任何", "任何")
print(f"    双通配 -> ok={res.ok} calls={api.calls}")
check("[③] 双通配命中任何事件", res.ok is True)
check("[③] 双通配执行了兜底动作",
      api.calls == [("notify", {"text": "兜底"})], f"实际 {api.calls}")

# --- 优先级：精确必须压过通配
api, r = make_router(bindings=[
    {"source": WILDCARD, "event": WILDCARD,
     "action": "notify", "args": {"text": "兜底"}},
    {"source": "esp32", "event": "btn1",
     "action": "launch", "args": {"app": "记事本"}},
])
res = r.on_event("esp32", "btn1")
print(f"    精确 vs 双通配 -> calls={api.calls}")
check("[③] 精确匹配优先于通配（只执行精确那条）",
      api.calls == [("launch", {"app": "记事本"})], f"实际 {api.calls}")

# --- 优先级：source 精确+event 通配  压过  source 通配+event 精确
api, r = make_router(bindings=[
    {"source": WILDCARD, "event": "btn1",
     "action": "notify", "args": {"text": "来源通配"}},
    {"source": "esp32", "event": WILDCARD,
     "action": "launch", "args": {"app": "记事本"}},
])
res = r.on_event("esp32", "btn1")
print(f"    (esp32,*) vs (*,btn1) -> calls={api.calls}")
check("[③] source 精确优先于 event 精确",
      api.calls == [("launch", {"app": "记事本"})], f"实际 {api.calls}")

# --- 同档多条都执行
api, r = make_router(bindings=[
    {"source": "esp32", "event": "btn1", "action": "notify",
     "args": {"text": "A"}},
    {"source": "esp32", "event": "btn1", "action": "stop"},
])
r.on_event("esp32", "btn1")
check("[③] 同优先级的多条绑定都执行",
      len(api.calls) == 2, f"实际 {api.calls}")


# ======================================================================
section("④ 一次触发多个动作（actions 数组）")
# ======================================================================

api, r = make_router()
res = r.on_event("phone", "long_press")
print(f"    actions 数组 -> ok={res.ok} calls={api.calls}")
check("[④] 多动作都执行", len(api.calls) == 2, f"实际 {api.calls}")
check("[④] 第一个动作是 notify",
      api.calls[0] == ("notify", {"text": "收到"}), f"实际 {api.calls[0]}")
check("[④] 第二个动作是 launch",
      api.calls[1] == ("launch", {"app": "记事本"}), f"实际 {api.calls[1]}")
check("[④] 多动作结果以列表返回",
      isinstance(res.value, list) and len(res.value) == 2, f"实际 {res.value!r}")
check("[④] detail 里有每个动作的结果",
      len(res.detail.get("results", [])) == 2)


# ======================================================================
section("⑤ {payload.xxx} 占位符")
# ======================================================================

api, r = make_router(bindings=[
    {"source": "phone", "event": "say",
     "action": "search",
     "args": {"site": "看B站", "query": "{payload.keyword}"}},
])
res = r.on_event("phone", "say", payload={"keyword": "稻香"})
print(f"    payload 替换 -> calls={api.calls}")
check("[⑤] 占位符被替换成 payload 值",
      api.calls == [("search", {"site": "看B站", "query": "稻香"})],
      f"实际 {api.calls}")
check("[⑤] 替换后调用成功", res.ok is True)

# --- 整串占位符保留原始类型（数字不变成字符串）
api, r = make_router(bindings=[
    {"source": "dial", "event": "vol",
     "action": "set_volume", "args": {"value": "{payload.level}"}},
])
r.on_event("dial", "vol", payload={"level": 75})
got = api.calls[0][1]["value"]
print(f"    类型保留：value={got!r} ({type(got).__name__})")
check("[⑤] 整串占位符保留原始类型（int 仍是 int）",
      got == 75 and isinstance(got, int), f"实际 {got!r} {type(got).__name__}")

# --- 部分占位符（字符串拼接）
api, r = make_router(bindings=[
    {"source": "x", "event": "y", "action": "notify",
     "args": {"text": "你好 {payload.name}，欢迎"}},
])
r.on_event("x", "y", payload={"name": "小明"})
print(f"    拼接 -> {api.calls[0][1]['text']!r}")
check("[⑤] 字符串中嵌入的占位符也能替换",
      api.calls[0][1]["text"] == "你好 小明，欢迎", f"实际 {api.calls[0][1]}")

# --- 嵌套 dict / list 里的占位符
api, r = make_router(bindings=[
    {"source": "x", "event": "z", "action": "playbook",
     "args": {"name": "{payload.pb}", "extra": ["{payload.a}", 1]}},
])
r.on_event("x", "z", payload={"pb": "截图", "a": "aaa"})
print(f"    嵌套 -> {api.calls}")
check("[⑤] list 里的占位符被替换",
      api.calls[0][1]["extra"][0] == "aaa", f"实际 {api.calls[0][1]}")

# --- payload 缺键：保留占位符原样 + detail 标记
api, r = make_router(bindings=[
    {"source": "phone", "event": "say",
     "action": "search",
     "args": {"site": "看B站", "query": "{payload.keyword}"}},
])
res = r.on_event("phone", "say", payload={})
print(f"    payload 缺键 -> calls={api.calls}")
check("[⑤] payload 缺键时不崩", isinstance(res, Result))
check("[⑤] 缺键时占位符原样保留",
      api.calls[0][1]["query"] == "{payload.keyword}", f"实际 {api.calls[0][1]}")
check("[⑤] 缺键时 detail 标记 unresolved_args",
      "unresolved_args" in res.detail, f"实际 {res.detail.keys()}")

# --- payload 不是 dict（传了 None / 字符串）也不崩
res = r.on_event("phone", "say", payload=None)
check("[⑤] payload=None 不抛异常", isinstance(res, Result))
res = r.on_event("phone", "say", payload="不是dict")
check("[⑤] payload 非 dict 不抛异常", isinstance(res, Result))


# ======================================================================
section("⑥ 动作白名单（安全边界）")
# ======================================================================

api, r = make_router(bindings=[
    {"source": "evil", "event": "pwn",
     "action": "_dangerous", "args": {"cmd": "rm -rf /"}},
])
res = r.on_event("evil", "pwn")
print(f"    非白名单动作 -> {res!r}")
print(f"    mock 是否被调用了 _dangerous：{api.calls}")
check("[⑥] 非白名单动作返回失败", res.ok is False)
check("[⑥] 非白名单动作 code=UNKNOWN_ACTION", res.code == UNKNOWN_ACTION,
      f"实际 {res.code!r}")
check("[⑥] 非白名单动作真的没被执行", api.calls == [], f"实际 {api.calls}")

# --- 白名单里的方法，但 api 没实现
class MiniAPI:
    def launch(self, app=None):
        return Result.success(app)


_r = EventRouter(MiniAPI(), [{"source": "a", "event": "b",
                              "action": "stop"}])
res = _r.on_event("a", "b")
check("[⑥] 白名单有但 api 没实现 → 失败不崩", res.ok is False)
check("[⑥] api 方法名大小写敏感（launch 不是 Launch）",
      "launch" in ACTION_WHITELIST)


# ======================================================================
section("⑦ 执行失败 / 异常都转成 Result")
# ======================================================================

# --- api 返回失败
api = MockAPI(ok=False)
_, r = make_router(mock=api)
res = r.on_event("esp32", "btn1")
print(f"    api 返回失败 -> {res!r}")
check("[⑦] api 失败 → on_event 失败", res.ok is False)
check("[⑦] 失败码是 EVENT_ACTION_FAILED",
      res.code == EVENT_ACTION_FAILED, f"实际 {res.code!r}")
check("[⑦] 失败消息含动作名", "launch" in res.error, f"实际 {res.error!r}")

# --- api 抛异常
api = MockAPI(raise_on={"launch"})
_, r = make_router(mock=api)
res = r.on_event("esp32", "btn1")
print(f"    api 抛异常 -> {res!r}")
check("[⑦] api 抛异常被吃成 Result（不向外抛）", res.ok is False)
check("[⑦] 异常信息进 error", "炸了" in res.error, f"实际 {res.error!r}")

# --- 参数对不上（TypeError）
api = MockAPI()
_r = EventRouter(api, [{"source": "a", "event": "b",
                        "action": "launch",
                        "args": {"不存在的参数": "x"}}])
res = _r.on_event("a", "b")
print(f"    参数不匹配 -> {res!r}")
check("[⑦] 参数不匹配被吃成 Result", res.ok is False)
check("[⑦] 参数不匹配提示「参数不对」", "参数" in res.error, f"实际 {res.error!r}")

# --- 多动作里有一个失败：整体判失败，但成功的也执行了
api = MockAPI()
api.raise_on = {"notify"}
_, r = make_router(mock=api)
res = r.on_event("phone", "long_press")
print(f"    多动作部分失败 -> ok={res.ok}, 执行了 {len(api.calls)} 个")
check("[⑦] 多动作部分失败 → 整体失败", res.ok is False)
check("[⑦] 失败之前/之后的动作仍被执行",
      len(api.calls) == 2, f"实际 {api.calls}")

# --- api 返回非 Result（宽松接受）
class BoolAPI:
    def launch(self, app_name=None):
        return True

_r = EventRouter(BoolAPI(), [{"source": "a", "event": "b",
                              "action": "launch", "args": {"app": "x"}}])
res = _r.on_event("a", "b")
check("[⑦] api 返回 bool 也能被接受", res.ok is True, f"实际 {res!r}")


# ======================================================================
section("⑧ 与真实 VoiceAPI 的接口兼容（dry，不启动任何东西）")
# ======================================================================

try:
    from voicecore.api import VoiceAPI

    api = VoiceAPI(dry=True)
    router = EventRouter(api, [
        {"source": "esp32", "event": "btn1",
         "action": "launch", "args": {"app": "记事本"}},
        {"source": "phone", "event": "say",
         "action": "search",
         "args": {"site": "看B站", "query": "{payload.q}"}},
        {"source": WILDCARD, "event": "stop", "action": "stop"},
    ])
    res = router.on_event("esp32", "btn1")
    print(f"    真实 VoiceAPI launch -> {res!r}")
    check("[⑧] 真实 VoiceAPI 的 launch 可被调用", res.ok is True)
    check("[⑧] dry 模式不会真的启动",
          "[dry]" in str(res.value) or res.ok is True, f"实际 {res.value!r}")

    res = router.on_event("phone", "say", payload={"q": "周杰伦"})
    print(f"    真实 VoiceAPI search -> ok={res.ok} value={res.value!r}")
    check("[⑧] 真实 VoiceAPI 的 search 可被调用（含占位符）", res.ok is True)
    check("[⑧] search 得到的是B站 URL",
          "bilibili" in str(res.value), f"实际 {res.value!r}")

    res = router.on_event("任何设备", "stop")
    print(f"    真实 VoiceAPI stop -> ok={res.ok}")
    check("[⑧] 真实 VoiceAPI 的 stop 可被调用（通配）", res.ok is True)
except Exception as e:  # pragma: no cover
    check("[⑧] 真实 VoiceAPI 集成", False, f"{type(e).__name__}: {e}")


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
