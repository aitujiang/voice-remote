# -*- coding: utf-8 -*-
"""voicecore.event_bus —— 事件总线 + 双通道发射器（EventBus / Emit）

===============================================================================
它解决什么问题
===============================================================================

现在 UI 出口只有两种：``print``（人看）和 ``voicecore.log``（滚动日志）。
要做桌面界面，光有这两样不够——GUI 需要**结构化的、可以订阅的事件**：

    · 「现在命中 Tier 1，匹配到记事本」→ 面板高亮那一行
    · 「切换到 listening 状态」       → 麦克风图标变亮
    · 「执行完成，耗时 0.42s」         → 进度条归位

而同时，**控制台的输出一个字都不能变**（1391 项测试和用户的既有习惯都依赖它）。

所以要的是「一次发射，两个出口」：

    业务代码
       │  emit.tier(1, "记事本", "精确匹配「记事本」")
       ▼
    bus.publish({"type": "tier", ...})   ──► 订阅者（GUI / 日志 / 测试）
       │
       └─ _console("  [Tier 1] 记事本  (精确匹配「记事本」)")  ──► 屏幕

===============================================================================
为什么叫 event_bus 而不是 events
===============================================================================

``voicecore/events.py`` 已经被 EventRouter 占用（ESP32/手机硬件事件 → 动作查表），
是另一套子系统。本模块是**UI 事件总线**，职责完全不同，所以单独一个文件。
需要总线时：``from voicecore.event_bus import emit, bus``

===============================================================================
控制台格式：为什么每个方法都要盯死字符串
===============================================================================

``_console()`` 不做任何加工，只是「把传进来的字符串原样写出去并补一个换行」，
等价于 ``print(s)``。因此每个 emit 方法里的 f-string 必须和改造前的 print
**逐字符一致**（包括行首缩进、双空格、中文括号）。

举几个必须精确的例子：

    emit.tier(1, "记事本", "精确匹配「记事本」")
        → "  [Tier 1] 记事本  (精确匹配「记事本」)"
                     ↑↑ 中间是两个空格，tier 和 matched 之间两个空格

    emit.audio("record", dur=1.2, peak=3200)
        → "  录音 1.2s  峰值 3200"
              ↑dur 保留 1 位小数   ↑峰值取整

    emit.result(True, action="早启动", message="记事本 已启动（exe）")
        → "[OK] 记事本 已启动（exe）"

===============================================================================
线程安全
===============================================================================

lan_voice.py 用 ThreadingHTTPServer，多个线程会同时发事件。因此：

  · 订阅者列表用 RLock 保护，遍历时先取快照，避免「遍历中有人增删」炸掉
  · 单个订阅者抛异常**不能**影响别的订阅者，也不能影响发布方
  · ``recent()`` 用 deque(maxlen=N)，天然有界，不会吃内存

===============================================================================
用法
===============================================================================

    from voicecore.event_bus import bus, emit

    bus.subscribe(lambda e: print("GUI 收到:", e["type"]))
    emit.tier(1, "记事本", "精确匹配「记事本」")
    emit.session("s-1", "asr", text="打开记事本")
    emit.status("listening")
    emit.result(True, message="记事本 已启动（exe）", elapsed=0.42)
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime

__all__ = [
    "EventBus",
    "Emit",
    "bus",
    "emit",
    "set_console",
    "get_console",
    "EVENT_TYPES",
    "STATES",
    "SESSION_PHASES",
    "AUDIO_KINDS",
]

# ================================================================ 常量

#: 会话阶段。顺序大致就是一次完整交互的流程。
SESSION_PHASES = ("start", "record", "asr", "route", "exec", "done")

#: 助手状态机。GUI 拿这个驱动动画/图标。
STATES = ("idle", "listening", "thinking", "speaking", "error")

#: 音频事件种类。
AUDIO_KINDS = ("record", "play", "level")

#: 本模块会发出的全部事件类型（给 UI 做 provider / 文档用）。
EVENT_TYPES = (
    "tier",        # 路由命中
    "nomatch",     # 没匹配到
    "session",     # 会话阶段
    "status",      # 状态切换
    "audio",       # 音频
    "result",      # 执行结果
    "log",         # 桥接 voicecore.log
    "config",      # 配置变化
)

#: recent() 默认保留多少条
DEFAULT_RECENT = 100


def _now_iso() -> str:
    """统一的时间戳格式（本地时间，带毫秒）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


# ================================================================ 事件总线

class EventBus:
    """线程安全的事件总线。

    订阅者是一个 ``fn(event: dict)`` 回调。事件是普通 dict：

        {"type": "tier", "tier": 1, "matched": "记事本",
         "reason": "精确匹配「记事本」", "text": "", "ts": "..."}

    设计上的几个克制：
      · ``publish`` 不复制事件体（性能），但订阅者**不要**修改它
      · 订阅者异常被吞掉并记到 ``last_errors``，绝不向外抛
      · 没有订阅者时 publish 几乎零开销（只进 deque）
    """

    def __init__(self, recent_size: int = DEFAULT_RECENT, echo: bool = False):
        self._lock = threading.RLock()
        self._subs: list = []
        self._recent = deque(maxlen=max(int(recent_size), 1))
        self._seq = 0
        # echo=True 时把每个事件打到 stderr，用于排错；正常关着
        self.echo = echo
        # 最近若干次订阅者异常，方便定位「为什么 GUI 没收到」
        self.last_errors: deque = deque(maxlen=20)
        self.published = 0

    # ------------------------------------------------------------ 订阅

    def subscribe(self, fn) -> bool:
        """订阅。返回 False 表示 fn 不可调用或已经订阅过（幂等）。

        用 `==` 而不是 `is` 比较：`obj.append` 每次取都是一个新的 bound method
        对象，但 `a.append == a.append` 为 True，这样重复订阅才能被正确识别。
        """
        if not callable(fn):
            return False
        with self._lock:
            if any(s == fn for s in self._subs):
                return False
            self._subs.append(fn)
            return True

    def unsubscribe(self, fn) -> bool:
        """退订。返回是否真的移除了一个订阅者。"""
        with self._lock:
            for i, s in enumerate(self._subs):
                if s == fn:
                    del self._subs[i]
                    return True
            return False

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def clear_subscribers(self, keep=None):
        """清空订阅者（测试收尾用）。keep 可以保留一个特定回调。"""
        with self._lock:
            self._subs = [keep] if keep is not None else []

    # ------------------------------------------------------------ 发布

    def publish(self, event: dict) -> dict:
        """发布一个事件。

        · 自动补 ``ts``（时间戳）和 ``seq``（单调序号，UI 可用来断线重连对账）
        · 线程安全；订阅者异常不影响发布方和其它订阅者
        · 返回实际发出的事件（已补好 ts/seq），方便调用方直接使用
        """
        if not isinstance(event, dict):
            event = {"type": "invalid", "payload": event}

        with self._lock:
            self._seq += 1
            event.setdefault("ts", _now_iso())
            event.setdefault("seq", self._seq)
            event.setdefault("type", "unknown")
            self._recent.append(event)
            self.published += 1
            subs = list(self._subs)      # 快照：遍历期间增删不影响本次分发

        if self.echo:
            try:
                sys.stderr.write(f"[event] {event}\n")
            except Exception:
                pass

        for fn in subs:
            try:
                fn(event)
            except Exception:
                # 一个订阅者坏了不能拖垮别人，也不能让业务代码崩
                self.last_errors.append(
                    f"{getattr(fn, '__name__', fn)}: {traceback.format_exc(limit=2)}")
        return event

    # ------------------------------------------------------------ 回看

    def recent(self, n: int = DEFAULT_RECENT) -> list:
        """最近 n 条事件（给 UI 初始化时补齐界面用）。返回副本。"""
        with self._lock:
            items = list(self._recent)
        if n is None or n <= 0:
            return []
        return items[-int(n):]

    def clear(self):
        """清空 recent（订阅者不动）。"""
        with self._lock:
            self._recent.clear()


# ================================================================ 全局单例

#: 全局总线。UI / 测试都订阅这一个。
bus = EventBus()


# ================================================================ 控制台出口

_console_lock = threading.RLock()
_console_fn = None          # 可被 set_console 替换（测试里塞 StringIO）


def set_console(fn=None):
    """替换控制台出口。

    · ``set_console(None)``  恢复成 ``print``（默认）
    · ``set_console(func)``  换成任意 ``f(text)``，用于测试捕获或重定向

    约定：传入的函数接收**一整行文本（不含换行）**，由它负责输出。
    默认实现会自己补换行，所以默认行为与 ``print(s)`` 完全一致。
    """
    global _console_fn
    with _console_lock:
        _console_fn = fn


def get_console():
    """返回当前控制台出口函数。"""
    return _console_fn


def _console(text: str = ""):
    """把一行原样写到控制台。等价于 ``print(text)``。

    不做任何前缀/颜色/时间戳加工——保证「改造后逐字不变」。
    整行一次 write，多线程下不会把半行插进别人的输出里。
    """
    fn = _console_fn
    with _console_lock:
        if fn is not None:
            fn(text)
            return
        try:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except Exception:
            # 极端情况（stdout 已关闭）不能让业务逻辑崩
            pass


# ================================================================ 发射器

class Emit:
    """双通道发射器：每次调用先 publish 结构化事件，再按原格式输出到控制台。

    所有方法的共同模式：

        def xxx(self, ...):
            self._bus.publish({"type": "xxx", ...})
            _console("原 print 的字符串")
    """

    def __init__(self, event_bus: EventBus = None):
        self._bus = event_bus if event_bus is not None else bus

    # 允许测试换一个独立总线，避免污染全局 recent
    @property
    def bus(self) -> EventBus:
        return self._bus

    def _publish(self, payload: dict) -> dict:
        return self._bus.publish(payload)

    # ============================================================ 路由

    def tier(self, tier, matched, reason, text="", console=True):
        """路由命中。

        控制台：``  [Tier 1] 记事本  (精确匹配「记事本」)``
        （tier 与 matched 之间两个空格，matched 与括号之间也是两个空格）

        ``console=False`` 时只发事件、不打印 —— route() 用这个模式，
        因为屏幕上那一行已经由它自己的 emit 回调打过了。
        """
        self._publish({"type": "tier", "tier": tier, "matched": matched,
                       "reason": reason, "text": text or ""})
        if console:
            _console(f"  [Tier {tier}] {matched}  ({reason})")

    def nomatch(self, text, reason="", console=True):
        """没匹配到任何任务。

        控制台（给了 reason 时）：``  XX {reason}``
        """
        self._publish({"type": "nomatch", "text": text or "",
                       "reason": reason or ""})
        if console and reason:
            _console(f"  XX {reason}")

    # ============================================================ 会话

    def session(self, sid, phase, **kw):
        """会话阶段事件。

        phase: start / record / asr / route / exec / done
        额外字段（text / apps / tier / elapsed ...）原样带上，不输出到控制台
        —— 会话事件只进总线，屏幕上的文字由具体业务代码自己负责。
        """
        ev = {"type": "session", "sid": sid, "phase": phase}
        if kw:
            ev.update(kw)
        return self._publish(ev)

    # ============================================================ 状态

    def status(self, state):
        """助手状态切换：idle / listening / thinking / speaking / error。

        只发事件，**不**输出到控制台（原来屏幕上没有这类行）。
        """
        return self._publish({"type": "status", "state": state})

    # ============================================================ 音频

    #: 音频字段 -> 中文标签（屏幕格式沿用原 print）
    _LABELS = {
        "dur": None,          # 特殊：`1.2s`
        "peak": "峰值",
        "value": "音量",
        "idx": "设备",
        "name": "名称",
        "thr": "阈值",
    }

    #: kind -> 控制台动作名
    _KIND_LABEL = {"record": "录音", "play": "播放", "level": "电平"}

    def audio(self, kind, **kw):
        """音频事件。

        kind: record / play / level
        控制台（record 且有 dur/peak 时）：``  录音 1.2s  峰值 3200``
        其它字段（如 idx/name）也按「中文标签 + 值」追加，和原 print 对齐。
        """
        self._publish({"type": "audio", "kind": kind, **kw})
        label = self._KIND_LABEL.get(kind, kind)
        _console(self._fmt_audio(label, kw))

    def _fmt_audio(self, action: str, fields: dict) -> str:
        """生成 ``  录音 1.2s  峰值 3200`` 这种行。

        规则（对应原来用 f-string 写的 print）：
          · 行首两空格；action 和第一个字段之间**一个**空格
          · dur 保留 1 位小数并带 s
          · 已知字段用中文标签，浮点取整、整数原样
          · 未知字段原样 ``key value``
        """
        head = f"  {action}"
        tail: list = []
        first = True
        for key, val in fields.items():
            if key == "dur":
                shown = f"{float(val):.1f}s"
            else:
                label = self._LABELS.get(key, key)
                numeric = f"{val:.0f}" if isinstance(val, float) else f"{val}"
                shown = f"{label} {numeric}" if label else numeric
            if first:
                head += f" {shown}"
                first = False
            else:
                tail.append(shown)
        return "  ".join([head] + tail) if tail else head

    # ============================================================ 执行结果

    def result(self, ok, action="", target="", message="", elapsed=0.0, **kw):
        """执行结果。

        控制台：``[OK] {message}`` / ``[XX] {message}``
        （``action``/``target`` 只进总线。）

        注意：``console`` 关键字可关掉控制台输出（默认 True）。
        route() 这种「屏幕上已经打印过结果」的地方要传 ``console=False``，
        否则会出现重复的一行。
        """
        console = kw.pop("console", True)
        ev = {"type": "result", "ok": bool(ok), "action": action,
              "target": target, "message": message or "",
              "elapsed": float(elapsed or 0.0)}
        if kw:
            ev.update(kw)
        self._publish(ev)
        if console:
            _console(f"[{'OK' if ok else 'XX'}] {message}")

    def result_indent(self, ok, message="", action="", target="",
                      elapsed=0.0, **kw):
        """带两空格缩进的执行结果 —— 对应原 ``  OK xxx`` / ``  XX xxx``。

        route() 里用的是这种（行首两空格 + OK/XX + 空格 + 消息）。
        ``console=False`` 时只发事件、不打印。
        """
        console = kw.pop("console", True)
        ev = {"type": "result", "ok": bool(ok), "action": action,
              "target": target, "message": message or "",
              "elapsed": float(elapsed or 0.0)}
        if kw:
            ev.update(kw)
        self._publish(ev)
        if console:
            _console(f"  {'OK' if ok else 'XX'} {message}")

    # ============================================================ 日志

    def log(self, level, text, **kw):
        """桥接 voicecore.log：既发事件，也按原样输出到控制台。

        用于「原来是 print、现在想同时进日志和 UI」的行。
        控制台输出**不附加前缀**，保持逐字不变。
        """
        ev = {"type": "log", "level": str(level).upper(), "text": text or ""}
        if kw:
            ev.update(kw)
        self._publish(ev)
        _console(text)

    # ============================================================ 配置

    def config(self, key, old, new):
        """配置变化（音量、模型、模式等）。只发事件，不打印。"""
        return self._publish({"type": "config", "key": key,
                              "old": old, "new": new})


#: 全局发射器
emit = Emit()


# ================================================================ 自测入口

def _demo():
    """极简演示：订阅后发几类事件，看控制台和结构化输出是否一致。"""
    def on_event(e):
        sys.stderr.write(f"  [bus] {e['type']}: "
                         f"{ {k: v for k, v in e.items() if k not in ('ts', 'seq')} }\n")

    bus.subscribe(on_event)
    emit.tier(1, "记事本", "精确匹配「记事本」")
    emit.audio("record", dur=1.2, peak=3200)
    emit.result(True, message="记事本 已启动（exe）", elapsed=0.42)
    emit.status("idle")
    bus.unsubscribe(on_event)


if __name__ == "__main__":
    _demo()
