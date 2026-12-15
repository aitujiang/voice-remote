# -*- coding: utf-8 -*-
"""voicecore.router —— 四层路由
    Tier 1.3  搜索（「搜B站 周杰伦」）
    Tier 1.25 能力（「音量调到70」）
    Tier 1    应用（「打开记事本」）
    Tier 1.5  剧本（「点击确定」）
    Tier 1.7  索引（「打开桌面」）
    Tier 2    本地 AI 兜底
route() 不再直接 print：所有过程输出走 emit 回调（None = 静默），
返回值是 RouteResult（结构化结果），老代码 `if route(...)` 依然成立。"""

import time
import uuid

from voicecore import capabilities, config, matching, minor_mode, safety

# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
from voicecore.actions import (
    act_click, act_focus, act_input, act_input_focused,
    act_key, act_kill, act_notify, act_ocr_click,
    act_open_app, act_open_index, act_open_url, act_uia_dump,
    act_volume, act_wait, act_wait_for, emergency_stop,
    launch_and_wait,
)
from voicecore.capabilities import _init_capabilities, apply_capability, match_capability
from voicecore.config import fill
from voicecore.matching import (
    ai_available, ai_classify, index_find, match_app,
    match_playbook, match_search,
)
from voicecore.safety import _ABORT
from voicecore.text import a, is_compound
# ================================================================ 剧本执行

# ================================================================ 剧本执行

ACTIONS = {
    "open_url": lambda s, p, a, d: act_open_url(s.get("url", ""), p, d),
    "open_app": lambda s, p, a, d: act_open_app(s.get("app", ""), a, p, d),
    "focus": lambda s, p, a, d: act_focus(s.get("app", ""), a, p, d),
    "kill": lambda s, p, a, d: act_kill(fill(s.get("process", ""), p), d),
    "set_volume": lambda s, p, a, d: act_volume(s, p, d),
    "emergency_stop": lambda s, p, a, d: emergency_stop(dry=d),
    "notify": lambda s, p, a, d: act_notify(fill(s.get("text", ""), p), d),
    "wait": lambda s, p, a, d: act_wait(s.get("seconds", 1), d),
    # --- 通用 UI 控制 ---
    "click": lambda s, p, a, d: act_click(s, p, d),
    "input": lambda s, p, a, d: act_input(s, p, d),
    "key": lambda s, p, a, d: act_key(s, p, d),
    "wait_for": lambda s, p, a, d: act_wait_for(s, p, d),
    "ocr_click": lambda s, p, a, d: act_ocr_click(s, p, d),
    "uia_dump": lambda s, p, a, d: act_uia_dump(s, p, d),
    "input_focused": lambda s, p, a, d: act_input_focused(s, p, d),
    "open_index": lambda s, p, a, d: act_open_index(s, p, d),
}


def run_playbook(name, book, params, apps, dry=False, emit=None):
    """执行剧本。

    emit: 输出回调，None 表示用 print（保持原有直接调用的行为不变）。
          route() 内部会传自己的 emit（或 None 表示静默）。
    """
    if emit is None:
        emit = print
    steps = book.get("steps", [])
    on_error = book.get("on_error", "continue")
    halt_on = set(book.get("halt_on", []))
    errs = []

    for i, step in enumerate(steps, 1):
        # ③ 双层急停的第一层：每一步执行前检查取消标志。
        # 急停优先级高于任何在途命令，所以这里一旦发现就立刻中止，剩下的步骤全部不执行。
        if _ABORT["flag"]:
            emit(f"  !! 收到急停，第 {i} 步起中止（共 {len(steps)} 步）")
            return False, f"已被急停取消（执行到第 {i}/{len(steps)} 步）"

        action = step.get("action")
        label = fill(step.get("label", action), params)
        emit(f"  [{i}/{len(steps)}] {label}")

        fn = ACTIONS.get(action)
        if not fn:
            ok, msg = False, f"未知动作：{action}"
        else:
            try:
                ok, msg = fn(step, params, apps, dry)
            except Exception as e:
                ok, msg = False, f"异常：{e}"

        emit(f"       {'OK' if ok else 'XX'} {msg}")
        if not ok:
            errs.append((label, msg))
            if step.get("optional"):
                continue
            if action in halt_on or on_error == "stop":
                emit("  !! 关键步骤失败，中止")
                break

    return (not errs), (f"完成，{len(errs)} 步失败" if errs else "全部完成")


# ================================================================ 路由

try:
    from dataclasses import dataclass, field, asdict
except Exception:       # 极端环境兜底（Python 3.6）
    dataclass = None


if dataclass is not None:
    @dataclass
    class RouteResult:
        """route() 的结构化结果。

        字段含义：
          ok       是否成功执行
          tier     命中的层级：1 / 1.5 / 1.7 / 2；没命中为 None
          matched  命中的对象名（应用名/剧本名/索引条目名）；没命中为 None
          reason   为什么命中（如「精确匹配「记事本」」）/ 失败原因
          message  执行结果消息（launch_and_wait / run_playbook 返回的那句）
          elapsed  本次路由耗时（秒）
          text     原始输入
          dry      是否 dry-run
        """
        ok: bool = False
        tier: float = None
        matched: str = None
        reason: str = ""
        message: str = ""
        elapsed: float = 0.0
        text: str = ""
        dry: bool = False

        def as_dict(self):
            return asdict(self)

        def __bool__(self):
            # 兼容老代码把返回值当 bool 用（如 main 里的 sys.exit）
            return bool(self.ok)

        def __str__(self):
            return (f"RouteResult(ok={self.ok}, tier={self.tier}, "
                    f"matched={self.matched!r}, reason={self.reason!r})")
else:  # pragma: no cover
    class RouteResult:
        def __init__(self, ok=False, tier=None, matched=None, reason="",
                     message="", elapsed=0.0, text="", dry=False):
            self.ok, self.tier, self.matched = ok, tier, matched
            self.reason, self.message = reason, message
            self.elapsed, self.text, self.dry = elapsed, text, dry

        def as_dict(self):
            return dict(self.__dict__)

        def __bool__(self):
            return bool(self.ok)

        def __str__(self):
            return (f"RouteResult(ok={self.ok}, tier={self.tier}, "
                    f"matched={self.matched!r}, reason={self.reason!r})")


def _emit_maker(emit):
    """把 emit 规整成一个可调用对象；None → 什么都不做。"""
    if emit is None:
        return lambda *a, **k: None
    return emit


def _event_emit():
    """延迟取全局发射器（避免与 event_bus 形成循环 import）。

    任何异常都返回 None —— 事件总线是**旁路**，绝不能因为它影响路由本身。
    """
    try:
        from voicecore.event_bus import emit as _e
        return _e
    except Exception:
        return None


def _fire(fn_name, *args, **kwargs):
    """安全地发一个事件：找不到发射器或它抛异常都静默忽略。"""
    e = _event_emit()
    if e is None:
        return
    try:
        getattr(e, fn_name)(*args, **kwargs)
    except Exception:
        pass


def route(text, apps, books, dry=False, use_ai=True, emit=None):
    """把一句话路由到某个应用/剧本/索引条目。

    参数：
      emit  事件回调。传 print 则像以前一样输出到控制台；
            不传（None）则完全静默，只返回 RouteResult。
            也可以传任意 f(msg) 用来收集日志或显示到 GUI。

    返回：RouteResult（不再是 bool）。老代码里 `ok = route(...)` 自后
          用 `if ok:` 依然工作，因为 RouteResult.__bool__ 返回 .ok；
          但严格判断请用 `result.ok`。

    侧路：除屏幕输出外，还会向 EventBus 发结构化事件（session/status/result），
          供桌面 UI 订阅。这些事件**不改变任何屏幕输出**。
    """
    out = _emit_maker(emit)
    t0 = time.time()
    text = text if isinstance(text, str) else str(text)

    # F10 少数模式：录音层（audio）在松开 F9 时写入标记，这里消费一次；
    # 同时兼容「F10 此刻正按着」的实时情况。一次语音只生效一次，异常按 False。
    try:
        minor = minor_mode.minor_requested()
    except Exception:
        minor = False

    # 一次路由 = 一个会话。UI 用 sid 把「同一次交互」的多条事件串起来。
    sid = uuid.uuid4().hex[:12]

    # 能力表是「启动时初始化一次」的，但 route 也可能被测试/库调用方
    # 在没走 main() 的情况下直接调用，所以这里兜一次底（幂等，开销可忽略）。
    if len(capabilities.CAPS) == 0:
        _init_capabilities(apps)

    def done(ok, tier, matched, reason, message=""):
        # ④ 心跳：只要本次路由真的成功执行了，就 touch 一下。
        # 失败不 touch ——「执行器失联」必须能被 is_alive() 看出来，不能静默吞掉。
        if ok:
            safety.HEARTBEAT.touch()
        result = RouteResult(ok=ok, tier=tier, matched=matched, reason=reason,
                             message=message, elapsed=time.time() - t0,
                             text=text, dry=dry)
        # ---- 事件旁路：会话收尾 + 状态回落 + 结果 ----
        _fire("session", sid, "done", ok=ok, tier=tier, matched=matched,
              reason=reason, message=message, elapsed=result.elapsed, text=text)
        _fire("status", "idle" if ok else "error")
        _fire("result", ok, action=str(tier) if tier is not None else "",
              target=matched or "", message=message, elapsed=result.elapsed,
              sid=sid, text=text, console=False)
        return result

    # ---- 事件旁路：会话开始 ----
    _fire("session", sid, "start", text=text, dry=dry, use_ai=use_ai)
    _fire("status", "thinking")

    out(f"\n输入：{text}")

    # ---------------------------------------------------------------
    # Tier 0.9：用户规则（priority=first）
    # ---------------------------------------------------------------
    # 用户显式写的规则优先于任何内置匹配 —— 这是「用户说了算」。
    # 规则文件读不到 / 没有 first 规则时 match_rules 返回 None，原样往下走，
    # 所以**不需要**额外的开关，也不会让原有六层行为发生变化。
    rule_hit = _match_user_rule(text, "first")
    if rule_hit:
        return _run_user_rule(rule_hit, text, apps, books, dry, out, done,
                              0.9, sid)

    # Tier 1.3：准 API 搜索（「搜B站视频 周杰伦」）
    # 必须放在 Tier 1 之前：「搜B站 周杰伦」按包含匹配会被识别成「看B站」，
    # 那样只会打开首页，丢掉关键词。搜索意图明确，优先处理。
    s_name, s_url, s_reason = match_search(text, apps)
    if s_url:
        out(f"  [Tier 1.3] {s_name}  ({s_reason})")
        _fire("tier", 1.3, s_name, s_reason, text=text, console=False)
        ok, msg = act_open_url(s_url, {}, dry)
        out(f"  {'OK' if ok else 'XX'} {msg}")
        return done(ok, 1.3, s_name, s_reason, msg)
    # 是搜索指令但解析失败（缺关键词等）→ 直接报错，不要继续往下乱匹配
    if s_reason not in ("不是搜索指令", "没有应用配置 search", "输入为空"):
        out(f"  XX {s_reason}")
        return done(False, 1.3, None, s_reason, s_reason)

    # Tier 1.25：能力匹配（「音量调大」「音量调到70」）
    # 放在 1.3 之后、复合任务之前：
    #   · 搜索已经先截走了「搜B站…」，不会误伤
    #   · 必须早于 Tier 1 应用匹配，否则「声音大一点」里的名字可能被别的应用吃掉
    #   · 匹配不上时返回 None，Tier 1.5 的剧本（音量调大/音量调小/调音量）照旧生效
    cap_hit = match_capability(text)
    if cap_hit:
        cap, c_op, c_amt, c_reason = cap_hit
        out(f"  [Tier 1.25] 能力 {cap.name}  ({c_reason})")
        _fire("tier", 1.25, f"能力 {cap.name}", c_reason, text=text, console=False)
        ok, msg = apply_capability(cap, c_op, c_amt, dry=dry, emit=out)
        out(f"  {'OK' if ok else 'XX'} {msg}")
        return done(ok, 1.25, cap.name, c_reason, msg)

    # 复合任务跳过 Tier 1
    if is_compound(text):
        out("  [路由] 复合任务，跳过 Tier 1")
    else:
        name, how = match_app(text, apps)
        if name:
            out(f"  [Tier 1] {name}  ({how})")
            _fire("tier", 1, name, how, text=text, console=False)
            ok, msg = launch_and_wait(name, apps[name], dry)
            out(f"  {'OK' if ok else 'XX'} {msg}")
            return done(ok, 1, name, how, msg)

    # Tier 1.5
    bk, params, how = match_playbook(text, books)
    if bk:
        out(f"  [Tier 1.5] 剧本 {bk}  ({how})")
        _fire("tier", 1.5, f"剧本 {bk}", how, text=text, console=False)
        if params:
            out(f"  参数：{params}")
        ok, msg = run_playbook(bk, books[bk], params, apps, dry, emit=out)
        out(f"  {'OK' if ok else 'XX'} {msg}")
        return done(ok, 1.5, bk, how, msg)

    # Tier 1.7：任意应用/文件夹/文件索引（按当前文件模式过滤；F10 → 少数模式集合）
    hit, s = index_find(text, minor=minor)
    if hit:
        _kind = hit.get("kind")
        _extra = "，少数模式" if minor else ""
        out(f"  [索引] 「{hit['name']}」({_kind}, 匹配{s}{_extra})")
        _fire("tier", 1.7, hit["name"],
              f"索引匹配（{hit.get('kind')}, {s}）", text=text, console=False)
        # 文件条目带 path：把它一起交给 act_open_index。
        # 为什么不能只传 name：F10 少数模式下命中的 code 文件，在 act_open_index
        # 里再按名字查一次索引时，配置模式可能还是 common，会被模式过滤掉。
        step = {"target": hit["name"],
                "path": hit.get("path") or "",
                "kind": hit.get("kind") or ""}
        ok, msg = act_open_index(step, {}, dry)
        out(f"  {'OK' if ok else 'XX'} {msg}")
        return done(ok, 1.7, hit["name"], f"索引匹配（{hit.get('kind')}, {s}）", msg)

    # Tier 2：本地 AI
    if use_ai and ai_available():
        out(f"  [Tier 2] 本地 AI 分类中（{matching._AI['backend']}）...")
        kind, nm = ai_classify(text, apps, books)
        if kind == "app" and nm in apps:
            out(f"  [Tier 2] AI 判定 → 应用 {nm}")
            _fire("tier", 2, nm, "AI 判定 → 应用", text=text, console=False)
            ok, msg = launch_and_wait(nm, apps[nm], dry)
            out(f"  {'OK' if ok else 'XX'} {msg}")
            return done(ok, 2, nm, "AI 判定 → 应用", msg)
        if kind == "playbook" and nm in books:
            out(f"  [Tier 2] AI 判定 → 剧本 {nm}")
            _fire("tier", 2, f"剧本 {nm}", "AI 判定 → 剧本", text=text, console=False)
            ok, msg = run_playbook(nm, books[nm], {}, apps, dry, emit=out)
            out(f"  {'OK' if ok else 'XX'} {msg}")
            return done(ok, 2, nm, "AI 判定 → 剧本", msg)
        out("  [Tier 2] AI 也无法判断")

    # ---------------------------------------------------------------
    # Tier 1.9：用户规则（priority=last）
    # ---------------------------------------------------------------
    # 放在所有内置层之后：用户如果想让自己的规则「兜底」而不抢内置匹配，
    # 就把它设成 last。
    rule_hit = _match_user_rule(text, "last")
    if rule_hit:
        return _run_user_rule(rule_hit, text, apps, books, dry, out, done,
                              1.9, sid)

    out("  XX 没有匹配到任何任务")
    _fire("nomatch", text, "没有匹配到任何任务", console=False)
    return done(False, None, None, "没有匹配到任何任务", "没有匹配到任何任务")


def _match_user_rule(text, priority):
    """安全地查一次用户规则。任何异常都当作「没命中」。

    规则是**用户数据**，可能被手改坏；它坏掉绝不能把整条路由拖垮，
    更不能让内置六层失效。所以这里整段兜住。
    """
    try:
        from voicecore import rules as _rules
        hit = _rules.match_rules(text, priority=priority)
        return hit
    except Exception:
        return None


def _run_user_rule(hit, text, apps, books, dry, out, done, tier, sid):
    """执行命中的用户规则，并把结果包成 RouteResult。"""
    rule, caps, rest = hit
    name = rule.get("name", "")
    out(f"  [Tier {tier}] 规则「{name}」")

    try:
        from voicecore import rules as _rules
        res = _rules.execute_rule(rule, caps, rest, text, apps, books,
                                  dry=dry, emit=out)
        ok = bool(res.ok)
        # 成功时不用再附规则名（matched 里已经有了），失败时把原因说清楚
        msg = "" if ok else (res.error or "执行失败")
        # 每个动作的执行结果拼成人能读的一句
        detail = res.detail or {}
        acts = detail.get("actions") or []
        if acts:
            parts = []
            for a in acts:
                parts.append("%s%s" % ("✓" if a.get("ok") else "✗",
                                       a.get("label") or a.get("type")))
            summary = "；".join(parts)
            msg = summary if not msg else "%s（%s）" % (summary, msg)
        elif ok:
            msg = "全部完成"
    except Exception as e:            # noqa: BLE001
        ok, msg = False, f"规则执行异常：{e}"

    out(f"  {'OK' if ok else 'XX'} {msg}")
    _fire("tier", tier, name, "用户规则", text=text, console=False)
    return done(ok, tier, name, f"用户规则「{name}」", msg)


def route_verbose(text, apps, books, dry=False, use_ai=True, emit=None):
    """控制台/交互模式用：行为和 route() 一样，但默认把过程打印到屏幕。

    emit 不传时等价于 emit=print —— 也就是老版本的观感。
    """
    return route(text, apps, books, dry=dry, use_ai=use_ai,
                 emit=print if emit is None else emit)
