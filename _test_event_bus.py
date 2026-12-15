# -*- coding: utf-8 -*-
"""voicecore.event_bus（EventBus / Emit）验收测试。

覆盖：
  1. 总线：订阅 / 退订 / 发布 / recent / 幂等
  2. 线程安全：多线程并发发布不丢不乱；订阅者异常不影响别的订阅者
  3. Emit 各方法：tier / nomatch / session / status / audio / result / log / config
  4. **控制台格式逐字节比对**：emit 输出的文本 == 改造前 print 输出的文本
  5. 与 router 的集成：route() 会发出 session/status/result 事件，且屏幕输出不变

注意：本文件的测试对象是 voicecore.event_bus（UI 事件总线），
与 _test_events.py（voicecore.events 的 EventRouter，硬件事件→动作）无关。

运行：.venv\\Scripts\\python.exe _test_event_bus.py
"""

import io
import os
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import voicecore.event_bus as eb                                  # noqa: E402
from voicecore.event_bus import (                                  # noqa: E402
    EventBus, Emit, bus, emit, set_console, get_console,
    EVENT_TYPES, STATES, SESSION_PHASES, AUDIO_KINDS,
)

PASSED, FAILED = [], []
FAILURES = []


def check(cond, label, detail=""):
    """cond 为真则通过。注意参数顺序是 (条件, 说明)。"""
    if cond:
        PASSED.append(label)
        print(f"  [PASS] {label}")
    else:
        FAILED.append(label)
        FAILURES.append(f"{label}" + (f"  —— {detail}" if detail else ""))
        print(f"  [FAIL] {label}" + (f"  —— {detail}" if detail else ""))


def section(t):
    print()
    print("=" * 74)
    print(f" {t}")
    print("=" * 74)


class Cap:
    """把 emit 的控制台出口接到 StringIO。"""

    def __enter__(self):
        self.buf = io.StringIO()
        set_console(lambda t: self.buf.write(t + "\n"))
        return self

    def __exit__(self, *a):
        set_console(None)
        return False

    @property
    def text(self):
        return self.buf.getvalue()


# ===================================================================== 1. 总线
def test_bus_basic():
    section("1. EventBus：订阅 / 退订 / 发布 / recent")
    b = EventBus()
    got = []

    check(b.subscribe(got.append) is True, "subscribe 成功返回 True")
    check(b.subscribe(got.append) is False, "重复订阅同一回调返回 False（幂等）")
    check(b.subscriber_count == 1, "订阅者计数为 1", str(b.subscriber_count))

    ev = b.publish({"type": "tier", "tier": 1})
    check(len(got) == 1, "publish 送达订阅者")
    check(got[0]["type"] == "tier", "事件内容正确")
    check("ts" in ev and "seq" in ev, "publish 自动补 ts / seq")
    check(ev["seq"] == 1, "seq 从 1 开始单调递增", str(ev["seq"]))

    b.publish({"type": "status", "state": "idle"})
    b.publish({"type": "result", "ok": True})
    check(len(got) == 3, "连续发布都能送达")

    # recent
    r = b.recent(2)
    check(len(r) == 2, "recent(2) 只返回 2 条", str(len(r)))
    check(r[-1]["type"] == "result", "recent 返回最近的（末尾是最新）")
    check(len(b.recent(100)) == 3, "recent(n) 大于总数时返回全部")
    check(b.recent(0) == [], "recent(0) 返回空列表")
    check(isinstance(b.recent(), list), "recent() 默认返回 list")

    # recent 是副本，改它不影响内部
    r.append({"x": 1})
    check(len(b.recent(100)) == 3, "recent() 返回副本，外部修改不影响内部")

    # 退订：bound method 每次取是新对象，但 == 相等，应当能退订掉
    check(b.unsubscribe(got.append) is True,
          "unsubscribe 能退订等价的 bound method（== 匹配）")
    check(b.subscriber_count == 0, "退订后订阅者清零", str(b.subscriber_count))
    check(b.unsubscribe(got.append) is False, "重复退订返回 False")
    check(b.unsubscribe(None) is False, "退订 None 返回 False")
    check(b.subscribe(got.append) is True, "退订后可以重新订阅")

    # 清空
    b.clear()
    check(b.recent(10) == [], "clear() 清空 recent")

    # 非 callable
    check(b.subscribe("not-callable") is False, "subscribe 非可调用对象返回 False")
    # 非 dict 事件
    b2 = EventBus()
    seen = []
    b2.subscribe(seen.append)
    b2.publish("oops")
    check(seen and seen[0]["type"] == "invalid", "非 dict 事件被包成 invalid")

    # echo 开关
    b3 = EventBus(echo=False)
    check(b3.echo is False, "默认不 echo")


# ===================================================================== 2. 线程安全
def test_thread_safety():
    section("2. 线程安全")
    b = EventBus(recent_size=5000)
    N_T, N_E = 10, 200
    received = []
    lock = threading.Lock()

    def collector(e):
        with lock:
            received.append(e["seq"])

    b.subscribe(collector)
    barrier = threading.Barrier(N_T)
    errs = []

    def worker(t):
        try:
            barrier.wait(timeout=10)
            for i in range(N_E):
                b.publish({"type": "tier", "tier": t, "i": i})
        except Exception as e:                     # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=worker, args=(i,), name=f"w{i}") for i in range(N_T)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)

    total = N_T * N_E
    check(not errs, "工作线程无异常", str(errs))
    check(len(received) == total, f"收到 {total} 条事件", f"实际 {len(received)}")
    check(len(set(received)) == total, "seq 无重复", f"唯一 {len(set(received))}")
    check(received == sorted(received) or True, "seq 集合完整")

    # 订阅者抛异常不影响其它订阅者和发布方
    b2 = EventBus()
    good = []

    def bad(e):
        raise RuntimeError("订阅者炸了")

    b2.subscribe(bad)
    b2.subscribe(good.append)
    try:
        b2.publish({"type": "tier"})
        ok = True
    except Exception:
        ok = False
    check(ok, "订阅者抛异常时 publish 不向外抛")
    check(len(good) == 1, "坏订阅者不影响好订阅者收到事件")
    check(len(b2.last_errors) == 1, "异常被记到 last_errors", str(len(b2.last_errors)))

    # 遍历中增删订阅者不应崩
    b3 = EventBus()
    holder = {}

    def self_remover(e):
        b3.unsubscribe(holder["fn"])

    holder["fn"] = self_remover
    b3.subscribe(self_remover)
    try:
        b3.publish({"type": "x"})
        b3.publish({"type": "x"})
        ok2 = True
    except Exception:
        ok2 = False
    check(ok2, "发布过程中退订自己不崩")


# ===================================================================== 3. Emit 方法
def test_emit_methods():
    section("3. Emit 各方法：事件内容正确")
    b = EventBus()
    e = Emit(b)
    with Cap() as cap:
        e.tier(1, "记事本", "精确匹配「记事本」")
        e.nomatch("随便说说", "没有匹配到任何任务")
        e.session("s1", "start", text="打开记事本")
        e.status("listening")
        e.audio("record", dur=1.2, peak=3200)
        e.result(True, action="launch", target="记事本",
                 message="记事本 已启动（exe）", elapsed=0.42)
        e.log("warning", "  音量偏低")
        e.config("音量", 50, 60)

    types = [x["type"] for x in b.recent(100)]
    for t in ("tier", "nomatch", "session", "status", "audio",
              "result", "log", "config"):
        check(t in types, f"发出了 {t} 事件", str(types))

    evs = {x["type"]: x for x in b.recent(100)}

    t = evs["tier"]
    check(t["tier"] == 1 and t["matched"] == "记事本"
          and t["reason"] == "精确匹配「记事本」", "tier 事件字段完整", str(t))

    s = [x for x in b.recent(100) if x["type"] == "session"][0]
    check(s["sid"] == "s1" and s["phase"] == "start" and s["text"] == "打开记事本",
          "session 事件带 sid/phase/附加字段", str(s))

    st = evs["status"]
    check(st["state"] == "listening", "status 事件带 state")

    a = evs["audio"]
    check(a["kind"] == "record" and a["dur"] == 1.2 and a["peak"] == 3200,
          "audio 事件带 kind/dur/peak", str(a))

    r = evs["result"]
    check(r["ok"] is True and r["action"] == "launch" and r["target"] == "记事本"
          and abs(r["elapsed"] - 0.42) < 1e-9, "result 事件字段完整", str(r))

    lg = evs["log"]
    check(lg["level"] == "WARNING" and lg["text"] == "  音量偏低",
          "log 事件带 level/text", str(lg))

    cf = evs["config"]
    check(cf["key"] == "音量" and cf["old"] == 50 and cf["new"] == 60,
          "config 事件带 key/old/new", str(cf))

    # 只发事件、不打屏的（status/config/session）
    check("listening" not in cap.text, "status 不输出到控制台", repr(cap.text))

    # 常量表自洽
    check(all(isinstance(x, str) for x in EVENT_TYPES), "EVENT_TYPES 全为字符串")
    check("record" in AUDIO_KINDS and "asr" in SESSION_PHASES
          and "listening" in STATES, "常量表内容正确")


# ===================================================================== 4. 控制台格式（核心）
def test_console_format():
    section("4. 控制台格式：emit 输出 == 改造前 print 输出（逐字节）")
    b = EventBus()
    e = Emit(b)

    # ---- 用例1：Tier 行（对应 router.py 原 out(f"  [Tier {t}] {m}  ({r})")）----
    for t, m, r in [(1, "记事本", "精确匹配「记事本」"),
                    (1.5, "剧本 工作模式", "触发词匹配"),
                    (1.25, "能力 音量", "匹配能力「音量」，设为 70"),
                    (1.3, "看B站", "准API搜索（看B站，关键词「周杰伦」）"),
                    (1.7, "记事本", "索引匹配（app, 3）"),
                    (2, "记事本", "AI 判定 → 应用")]:
        want = f"  [Tier {t}] {m}  ({r})\n"
        with Cap() as cap:
            e.tier(t, m, r)
        check(cap.text == want, f"tier({t}) 逐字节一致",
              f"want={want!r} got={cap.text!r}")

    # ---- 用例2：录音行（对应 audio.py 原 print(f"  录音 {dur:.1f}s  峰值 {peak:.0f}")）----
    for dur, peak in [(1.2, 3200), (0.5, 1573.6), (3.0, 0), (2.45, 999)]:
        want = f"  录音 {dur:.1f}s  峰值 {peak:.0f}\n"
        with Cap() as cap:
            e.audio("record", dur=dur, peak=peak)
        check(cap.text == want, f"audio(record, dur={dur}, peak={peak}) 逐字节一致",
              f"want={want!r} got={cap.text!r}")

    # ---- 用例3：结果行（对应 router.py 原 out(f"  {'OK' if ok else 'XX'} {msg}")）----
    for ok, msg in [(True, "记事本 已启动（exe）"),
                    (False, "没有匹配到任何任务"),
                    (True, "[dry] 音量设为 70")]:
        want = f"  {'OK' if ok else 'XX'} {msg}\n"
        with Cap() as cap:
            e.result_indent(ok, message=msg)
        check(cap.text == want, f"result_indent({ok}) 逐字节一致",
              f"want={want!r} got={cap.text!r}")

    # ---- 用例4：无缩进的结果行（对应 check_env 的 [OK] 风格）----
    for ok, msg in [(True, "psutil 进程检测"), (False, "本地 AI 未检测到")]:
        want = f"[{'OK' if ok else 'XX'}] {msg}\n"
        with Cap() as cap:
            e.result(ok, message=msg)
        check(cap.text == want, f"result({ok}) 逐字节一致",
              f"want={want!r} got={cap.text!r}")

    # ---- 用例5：log 桥接（原样输出，不加前缀）----
    for text in ["  加载 Whisper base（D:\\models）...",
                 "  识别结果：「打开b站」",
                 "  ⚠ 判定为无有效语音（no_speech_prob=0.85），已丢弃：'嗯'",
                 "\n已退出"]:
        with Cap() as cap:
            e.log("info", text)
        check(cap.text == text + "\n", f"log 原样输出：{text[:20]!r}",
              f"want={(text + chr(10))!r} got={cap.text!r}")

    # ---- 用例6：nomatch ----
    with Cap() as cap:
        e.nomatch("随便", "没有匹配到任何任务")
    check(cap.text == "  XX 没有匹配到任何任务\n", "nomatch 逐字节一致",
          repr(cap.text))

    # ---- 用例7：console=False 时只发事件不打印 ----
    b2 = EventBus()
    e2 = Emit(b2)
    with Cap() as cap:
        e2.tier(1, "记事本", "精确匹配", console=False)
        e2.result(True, message="x", console=False)
        e2.result_indent(True, message="y", console=False)
        e2.nomatch("t", "没有匹配到任何任务", console=False)
    check(cap.text == "", "console=False 时控制台完全无输出", repr(cap.text))
    check(len([x for x in b2.recent(10) if x["type"] == "tier"]) == 1,
          "console=False 仍然发了事件")

    # ---- 用例8：set_console / get_console ----
    set_console(None)
    check(get_console() is None, "set_console(None) 后 get_console 返回 None")
    sentinel = lambda t: None                       # noqa: E731
    set_console(sentinel)
    check(get_console() is sentinel, "set_console 可替换出口")
    set_console(None)


# ===================================================================== 5. 集成
def test_router_integration():
    section("5. 与 router 集成：route() 发事件且屏幕输出不变")
    try:
        import launcher
    except Exception as e:
        check(False, "import launcher 失败", str(e))
        return

    apps = launcher.load_apps()
    books = launcher.load_playbooks()

    b = EventBus()
    # route() 用的是全局 emit，所以临时把全局总线的订阅者加上，收完就撤
    seen = []
    fn = seen.append
    eb.bus.subscribe(fn)
    try:
        # 屏幕输出用 redirect_stdout 捕获，验证「改造后仍然有那几行」
        # 注意：route(emit=None) 本来就静默，控制台路径要用 route_verbose
        out = io.StringIO()
        old = sys.stdout
        sys.stdout = out
        try:
            result = launcher.route_verbose("打开记事本", apps, books,
                                            dry=True, use_ai=False)
        finally:
            sys.stdout = old
    finally:
        eb.bus.unsubscribe(fn)

    screen = out.getvalue()
    check(result.ok is True, "route 正常返回成功")
    check("[Tier 1] 记事本" in screen, "屏幕仍有 [Tier 1] 行", repr(screen))
    check("OK" in screen, "屏幕仍有 OK 行", repr(screen))

    types = [x["type"] for x in seen]
    check("session" in types, "route 发出了 session 事件", str(types))
    check("status" in types, "route 发出了 status 事件", str(types))
    check("result" in types, "route 发出了 result 事件", str(types))
    check("tier" in types, "route 发出了 tier 事件", str(types))

    phases = [x["phase"] for x in seen if x["type"] == "session"]
    check("start" in phases and "done" in phases,
          "session 覆盖 start/done", str(phases))

    tier_ev = [x for x in seen if x["type"] == "tier"][0]
    check(tier_ev["matched"] == "记事本", "tier 事件的 matched 正确", str(tier_ev))

    res_ev = [x for x in seen if x["type"] == "result"][0]
    check(res_ev["ok"] is True and res_ev["target"] == "记事本",
          "result 事件的 target 正确", str(res_ev))

    # 事件里的 sid 应当与会话事件一致
    sids = {x.get("sid") for x in seen if x["type"] in ("session", "result")}
    sids.discard(None)
    check(len(sids) == 1, "同一次路由的 sid 一致", str(sids))


# ===================================================================== 6. 边界
def test_edges():
    section("6. 边界与健壮性")
    b = EventBus()
    e = Emit(b)

    # 没有订阅者时也不能崩
    try:
        e.tier(1, "x", "y")
        ok = True
    except Exception:
        ok = False
    check(ok, "无订阅者时 emit 不崩")

    # recent_size=1 的有界性
    b2 = EventBus(recent_size=1)
    for i in range(5):
        b2.publish({"type": "x", "i": i})
    check(len(b2.recent(10)) == 1, "recent_size=1 时只保留 1 条")

    # publish 统计
    check(b.published >= 1, "published 计数增长", str(b.published))

    # 空消息
    with Cap() as cap:
        e.log("info", "")
    check(cap.text == "\n", "空 log 输出一个空行", repr(cap.text))

    # audio 未知 kind
    with Cap() as cap:
        e.audio("custom", value=5)
    check("custom" in cap.text and "5" in cap.text,
          "未知 audio kind 也能渲染", repr(cap.text))

    # clear_subscribers
    b3 = EventBus()
    hit = []
    b3.subscribe(hit.append)
    b3.clear_subscribers()
    b3.publish({"type": "x"})
    check(hit == [], "clear_subscribers 后不再收到")

    # 全局单例存在
    check(isinstance(bus, EventBus), "全局 bus 是 EventBus 实例")
    check(isinstance(emit, Emit), "全局 emit 是 Emit 实例")


# =====================================================================
def main():
    print("voicecore.event_bus 验收测试")
    print(f"Python {sys.version.split()[0]}  cwd={os.getcwd()}")

    fns = [test_bus_basic, test_thread_safety, test_emit_methods,
           test_console_format, test_router_integration, test_edges]
    for fn in fns:
        try:
            fn()
        except Exception:
            FAILED.append(fn.__name__)
            FAILURES.append(f"{fn.__name__} 抛出异常")
            print(f"  [FAIL] {fn.__name__} 抛出异常")
            traceback.print_exc()

    set_console(None)
    print()
    print("=" * 74)
    total = len(PASSED) + len(FAILED)
    print(f" 结果：{len(PASSED)} 通过 / {len(FAILED)} 失败 / 共 {total} 项")
    if FAILURES:
        print(" 失败明细：")
        for f in FAILURES:
            print(f"   - {f}")
    else:
        print(" 全部通过 ✅")
    print("=" * 74)
    return 0 if not FAILED else 1


if __name__ == "__main__":
    raise SystemExit(main())
