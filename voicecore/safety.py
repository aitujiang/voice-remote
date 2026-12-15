# -*- coding: utf-8 -*-
"""voicecore.safety —— 安全模块
借鉴郊狼（DG-Lab）协议的 4 条设计：
  ① 上限是数据模型里的只读字段，而不是校验代码里的常量   → capabilities.ScalarLevel
  ② INCREASE / DECREASE / SET_TO 三分法                  → actions.act_set_volume(op=...)
  ③ 双层急停（取消在途命令 + 状态归零）                  → actions.emergency_stop / run_playbook
  ④ 心跳 + 超时即失效                                    → Heartbeat / route 成功时 touch
本模块只管「标志位和计时」，不含动作逻辑，避免和 actions 循环依赖。"""

import re
import time

# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
# （本模块无需额外 import）
# -- ③ 第一层：取消标志。run_playbook 每执行一步前检查它。
_ABORT = {"flag": False}

# 急停后音量归零到哪个安全值（不是 0，用户还要听得见反馈）
SAFE_VOLUME = 50
# ④ 心跳：超过这么久没有任何成功执行，就认为助手已失联
HEARTBEAT_MAX_IDLE = 300



# ---------------------------------------------------------------- ④ 心跳

class Heartbeat:
    """记录最近一次成功执行的时间；超时则视为「助手已失联」。

    抄郊狼的 BREAK / CLIENT_DISCONNECTED 语义：**执行器不在线必须是一等状态**，
    不能静默吞掉——否则用户以为成功了，这是最糟的失败模式。
    """

    def __init__(self, max_idle=HEARTBEAT_MAX_IDLE):
        self.max_idle = int(max_idle)
        self.last_ok = None      # 最近一次 touch() 的时间戳；None = 从没成功过
        self.count = 0           # 累计成功次数

    def touch(self):
        """成功执行一次 → 记下时间。"""
        self.last_ok = time.time()
        self.count += 1
        return self.last_ok

    def idle(self):
        """距上次成功过去了多少秒；从没成功过返回 None。"""
        if self.last_ok is None:
            return None
        return max(0.0, time.time() - self.last_ok)

    def is_alive(self, max_idle=None):
        """max_idle 秒内有过成功执行就算「在线」。从没成功过 = 离线。"""
        limit = self.max_idle if max_idle is None else int(max_idle)
        d = self.idle()
        return d is not None and d <= limit

    def describe(self, max_idle=None):
        """给 --check 用的一行说明。"""
        limit = self.max_idle if max_idle is None else int(max_idle)
        d = self.idle()
        if d is None:
            return f"离线（本进程还没成功执行过任何命令）"
        state = "在线" if d <= limit else "失联"
        return f"{state}（{d:.1f}s 前成功执行过，阈值 {limit}s，累计 {self.count} 次）"

    def __repr__(self):
        return (f"Heartbeat(last_ok={self.last_ok!r}, count={self.count}, "
                f"max_idle={self.max_idle})")


# route() 成功时 touch 这一颗
HEARTBEAT = Heartbeat()
