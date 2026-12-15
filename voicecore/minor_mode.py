# -*- coding: utf-8 -*-
"""voicecore.minor_mode —— F10 少数模式（录音期判定 + 短期状态 + 路由消费）

任务书规则：
  · 松开 F9 那一刻 F10 还按着  → 少数模式
  · 兜底：录音期间 F10 按过且持续 ≥0.3s → 也算少数模式

分工：
  · F10Tracker  只负责采样/计时；键盘读取与时钟都可注入，方便单测
  · 录音层（voicecore.audio.record_audio / record_audio_quiet）每帧调用
    tracker.sample()，松开 F9 时立刻 tracker.finish()，然后 mark_minor(...)
  · 路由层（voicecore.router.route）开头 consume_minor() 取本次指令是否少数模式，
    并立即清空，避免「上一次按了 F10，15 秒内所有指令都变少数」的残留。

为什么状态要带 TTL：
  · 录音失败/异常/进程被切走时可能没走到消费点；TTL 让残留自动失效。
  · 正常一次语音 = 一次 route() = 立刻 consume，TTL 只是最后一道保险。

为什么还要 is_f10_pressed()：
  · 文字指令/规则/剧本/外部 API 也可能在 F10 按住时触发；「F10 按着 → 少数模式
    集合」不只对录音有效。读取失败（没有 keyboard / 非 Windows）一律当 False。
"""

import threading
import time

MINOR_KEY_DEFAULT = "f10"
MINOR_HOLD_SECONDS = 0.3
STATE_TTL = 15.0

# ---- 状态：{minor: bool, ts: 最近一次写入时间} ----
_STATE = {"minor": False, "ts": 0.0}
_LOCK = threading.Lock()


def _keyboard():
    try:
        import keyboard
        return keyboard
    except Exception:
        return None


def is_f10_pressed(key=None):
    """当前是否按着 F10（读不到键盘/异常 → False，绝不抛）。"""
    kb = _keyboard()
    if kb is None:
        return False
    try:
        return bool(kb.is_pressed(key or MINOR_KEY_DEFAULT))
    except Exception:
        return False


def judge_minor(held_at_release, hold_seconds, threshold=MINOR_HOLD_SECONDS):
    """纯判定函数：松开 F9 时 F10 仍按着，或录音期间连续按住 ≥ threshold 秒。"""
    try:
        hold = float(hold_seconds or 0.0)
    except (TypeError, ValueError):
        hold = 0.0
    try:
        th = float(threshold)
    except (TypeError, ValueError):
        th = MINOR_HOLD_SECONDS
    return bool(held_at_release or hold >= th)


class F10Tracker:
    """录音期间的 F10 采样器。

    用法：
        tk = F10Tracker()                 # 默认读真实 keyboard / time.time
        while recording:
            tk.sample()                   # 每帧调用一次
        tk.finish()                       # 松开 F9 那一刻调用
        if tk.is_minor: mark_minor(True)

    计时语义：
      · 连续按住时长 = 本次按下到松开（或到 finish）的时间差；
      · 期间多次按放只取最长的一段连续按住（「持续 ≥0.3s」）；
      · held_at_release 只由 finish() 时的那次采样决定。
    """

    def __init__(self, key=None, threshold=MINOR_HOLD_SECONDS,
                 is_pressed=None, clock=None, auto_finish=False):
        self.key = key or MINOR_KEY_DEFAULT
        self.threshold = threshold
        self._is_pressed = is_pressed or (lambda: is_f10_pressed(self.key))
        self._clock = clock or time.time
        self.auto_finish = bool(auto_finish)
        self._down_at = None
        self.max_hold = 0.0
        self.sampled = 0
        self.held_at_release = False
        self._finished = False
        self._minor = False
        self._last_state = False

    def _read(self):
        try:
            return bool(self._is_pressed())
        except Exception:
            return False

    def _account(self, pressed, now):
        """把一次采样计入计时；返回当前是否按住。"""
        if pressed:
            if self._down_at is None:
                self._down_at = now
            held = now - self._down_at
            if held > self.max_hold:
                self.max_hold = held
        else:
            if self._down_at is not None:
                held = now - self._down_at
                if held > self.max_hold:
                    self.max_hold = held
                self._down_at = None
        self._last_state = pressed
        return pressed

    def sample(self, now=None):
        """采一次样；返回此刻 F10 是否按着。"""
        self.sampled += 1
        if self._finished:
            return self._last_state
        now = self._clock() if now is None else now
        pressed = self._account(self._read(), now)
        if self.auto_finish and not pressed:
            self.finish(now=now)
        return pressed

    def finish(self, now=None):
        """录音结束（松开 F9 那一刻）调用；冻结并返回是否少数模式。"""
        if self._finished:
            return self._minor
        now = self._clock() if now is None else now
        pressed = self._account(self._read(), now)
        self.held_at_release = bool(pressed)
        self._minor = judge_minor(self.held_at_release, self.max_hold,
                                  self.threshold)
        self._finished = True
        return self._minor

    @property
    def minor(self):
        """判定结果；未 finish 时按「当前是否按住 + 已累计时长」实时估算。"""
        if self._finished:
            return self._minor
        return judge_minor(self._last_state, self.max_hold, self.threshold)

    # 兼容两种写法：tk.is_minor / tk.minor
    @property
    def is_minor(self):
        return self.minor

    @property
    def finished(self):
        """是否已经 finish（避免重复采样/重复判定）。"""
        return self._finished


def mark_minor(flag, now=None):
    """记录「本次指令是否少数模式」。"""
    with _LOCK:
        _STATE["minor"] = bool(flag)
        _STATE["ts"] = time.time() if now is None else float(now)


def clear_minor():
    mark_minor(False)


def is_minor(now=None, ttl=None):
    """当前是否处于少数模式（不消费；TTL 过期自动 False）。"""
    now = time.time() if now is None else float(now)
    ttl = STATE_TTL if ttl is None else float(ttl)
    with _LOCK:
        if not _STATE["minor"]:
            return False
        return (now - _STATE["ts"]) <= ttl


def consume_minor(now=None, ttl=None):
    """取走并清空少数模式标记；一次语音只生效一次。"""
    now = time.time() if now is None else float(now)
    ttl = STATE_TTL if ttl is None else float(ttl)
    with _LOCK:
        active = bool(_STATE["minor"]) and ((now - _STATE["ts"]) <= ttl)
        _STATE["minor"] = False
        _STATE["ts"] = 0.0
        return active


def minor_requested(key=None):
    """路由层用：本次是否走少数模式集合。

    先消费录音期标记，再 OR 上「此刻 F10 是否按着」。
    任何异常都按 False 处理，绝不影响路由。
    """
    try:
        marked = consume_minor()
    except Exception:
        marked = False
    if marked:
        return True
    try:
        return is_f10_pressed(key)
    except Exception:
        return False
