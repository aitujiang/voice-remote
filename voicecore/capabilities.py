# -*- coding: utf-8 -*-
"""voicecore.capabilities —— 执行器抽象层（能力表）
把「用户说的话」翻译成「对某个设备的操作」，和具体设备解耦：
    语音 → router.route() → Tier 1.25 能力匹配 → Capability → targets → EXECUTORS
关键：能力对象自己知道边界（ScalarLevel 持有 value/limit，risk/confirm_above
声明危险阈值）。调用方只负责「找能力、传 op」，不许直接写 cap.value。
加一个「能调大调小的设备」只要 3 步：
  1) 写执行器签名 (op, value, dry=False) -> (ok, msg)
  2) 在 EXECUTORS 里登记 id
  3) 在 _init_capabilities() 里 CAPS.register(Capability(...))
不用改 route()，也不用加触发词表。"""

import re

from voicecore import _base, text
from voicecore.safety import SAFE_VOLUME



# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
from voicecore.config import normalize
# _emit_maker 与 router._emit_maker 实现完全一致（放在这里是为了避免循环导入）
def _emit_maker(emit):
    """把 emit 规整成一个可调用对象；None → 什么都不做。"""
    if emit is None:
        return lambda *a, **k: None
    return emit


# ================================================================ ScalarLevel

class ScalarLevel:
    """带上下限的连续量控制器。

    核心约束（抄郊狼的 a_limit / b_limit）：**上限由执行器侧拥有，控制侧只读**。
    `limit` 一旦在构造时设定，任何 apply() 都无法越过它——也**没有**任何方法能改它。
    控制侧（语音 / LLM）只能拿到读到的 limit 和自己的 value。
    """

    def __init__(self, name, value, limit, min_value=0):
        self.name = name
        self.min_value = int(min_value)
        if int(limit) < self.min_value:
            raise ValueError(f"{name}: limit({limit}) 不能小于 min_value({min_value})")
        self._limit = int(limit)
        self._value = self._clamp(int(value))

    # ---- 只读属性 ----

    @property
    def value(self):
        """当前值。写入同样受 [min_value, limit] 约束——上限是数据，写也越不过。"""
        return self._value

    @value.setter
    def value(self, v):
        self._value = self._clamp(v)

    @property
    def limit(self):
        """上限。只读：没有对应的 setter，赋值会抛 AttributeError。"""
        return self._limit

    @limit.setter
    def limit(self, _v):
        raise AttributeError(
            f"{self.name}.limit 是只读字段，由执行器侧拥有，控制侧不能修改")

    def _clamp(self, v):
        return max(self.min_value, min(self._limit, int(v)))

    @staticmethod
    def _num(v):
        """把外部来的值（可能是 "80" 这种字符串 / 80.0 这种浮点）规整成 int。"""
        return int(round(float(v)))

    def can(self, op, amount=None):
        """试算一次 op 会得到的结果，但不改变状态（给预览/确认用）。"""
        target = self._target(op, amount)
        return self._clamp(target)

    def _target(self, op, amount):
        op = (op or "set").strip().lower()
        if op in ("increase", "inc", "up", "raise"):
            # increase 不给 amount 时，按「一步」（总量的 10%，至少 1）
            step = self._num(amount) if amount is not None else max(1, self._limit // 10)
            return self.value + abs(step)
        if op in ("decrease", "dec", "down", "lower"):
            step = self._num(amount) if amount is not None else max(1, self._limit // 10)
            return self.value - abs(step)
        if op in ("set", "set_to", "abs"):
            if amount is None:
                return self.value
            return self._num(amount)
        raise ValueError(f"未知操作：{op}（只支持 set / increase / decrease）")

    def apply(self, op, amount=None):
        """执行一次操作，返回 (是否被上限/下限截断, 结果描述)。"""
        op_key = (op or "set").strip().lower()
        try:
            target = self._target(op_key, amount)
        except (ValueError, TypeError) as e:
            return False, f"{self.name}：{e}"
        new = self._clamp(target)
        clamped = (new != target)
        old, self.value = self.value, new

        if op_key.startswith("inc") or op_key in ("up", "raise"):
            verb = f"{self.name} +{amount if amount is not None else '一步'}"
        elif op_key.startswith("dec") or op_key in ("down", "lower"):
            verb = f"{self.name} -{amount if amount is not None else '一步'}"
        else:
            verb = f"{self.name} 设为 {target}"

        msg = f"{verb} → {new}（范围 {self.min_value}~{self._limit}）"
        if clamped:
            if target > self._limit:
                msg += f"；已截断到上限 {self._limit}"
            else:
                msg += f"；已截断到下限 {self.min_value}"
        return (not clamped), msg

    def __repr__(self):
        return (f"ScalarLevel({self.name!r}, value={self.value}, "
                f"limit={self._limit}, min_value={self.min_value})")


# ================================================================ 能力表

# ---- 能力表（执行器与目标映射） ----
# 能力类型
CAP_SCALAR = "scalar"       # 连续量：音量、亮度、强度（0-100 这种）
CAP_BOOL = "bool"           # 开关：开/关
CAP_TRIGGER = "trigger"     # 一次性动作：截图、锁屏

# 危险等级
RISK_SAFE = "safe"          # 可随意操作（音量、亮度）
RISK_GUARDED = "guarded"    # 超阈值要确认（郊狼强度、音量过高）
RISK_DANGER = "danger"      # 每次都要确认（锁门、关机、发消息）


class Capability:
    """一个「能力」= 一个可以用语音控制的抽象目标。

    它不关心背后是 PC 还是物理设备，只声明：
      · 能做什么（kind）
      · 范围（range）
      · 危险程度（risk）
      · 实际由谁来执行（targets，指向执行器）
      · 哪些说法算在说它（trigger_words）

    关于 trigger_words（这是防止误触发的关键）：
      能力名/别名只用来「精确指认」，而 trigger_words 才决定
      「含糊说法能不能落到这个能力上」。

      没有 trigger_words 的能力：必须完整说出能力名才算（「灯调到30」）。
      有 trigger_words 的能力：允许「大一点」这类省略主语的说法，
      但前提是句子里真的出现了这些词之一。

      反例（真实踩过的坑）：
        「打开西罗百版」——语音把「希沃白板」听错，句子里既没有
        「音量」也没有「大/小」，如果只看「能力表里只有一个 scalar」
        就落到音量，会变成「音量设为100」，在演讲现场是灾难。
    """

    def __init__(self, name, kind=CAP_SCALAR, value=0, limit=100, min_value=0,
                 targets=None, aliases=None, risk=RISK_SAFE,
                 confirm_above=None, confirm_below=None, unit="",
                 trigger_words=None):
        self.name = name
        self.kind = kind
        self.targets = list(targets or [])          # 执行器 id 列表
        self.aliases = list(aliases or [])
        # 只有出现这些词，才允许「未指名」的说法落到本能力
        self.trigger_words = [normalize(w) for w in (trigger_words or []) if w]
        self.risk = risk
        self.unit = unit
        self.confirm_above = confirm_above           # 超过此值要确认
        self.confirm_below = confirm_below
        # scalar 才有 level；其它类型不用
        self.level = None
        if kind == CAP_SCALAR:
            self.level = ScalarLevel(name, value, limit=limit, min_value=min_value)

    def has_trigger(self, normalized_text):
        """句子里有没有出现本能力的触发词。

        用于「没点名目标」的场景：必须证明这句话确实在说这个能力，
        而不是因为「表里只有它」就默认选它。
        """
        if not normalized_text:
            return False
        t = normalize(normalized_text)
        if not t:
            return False
        # 能力名/别名本身也算触发词（「音量调大」里的「音量」）
        pool = list(self.trigger_words) + [normalize(self.name)]
        pool += [normalize(a) for a in self.aliases]
        for w in pool:
            if w and len(w) >= 2 and w in t:
                return True
        # 单字触发词只在整句就是它的时候算（避免「灯」吞掉整句话）
        for w in pool:
            if w and len(w) == 1 and t == w:
                return True
        return False

    # ---- 只读视图 ----

    @property
    def value(self):
        return self.level.value if self.level else 0

    @property
    def limit(self):
        return self.level.limit if self.level else 0

    def needs_confirm(self, new_value):
        """这次操作要不要二次确认。抄郊狼「limit 内也要区分危险」的思路。"""
        if self.risk == RISK_DANGER:
            return True
        if self.risk == RISK_GUARDED:
            if self.confirm_above is not None and new_value > self.confirm_above:
                return True
            if self.confirm_below is not None and new_value < self.confirm_below:
                return True
        return False

    def matches(self, word):
        """这个词是不是指这个能力（名称 / 别名）。"""
        if not word:
            return False          # None / "" 都要安全返回 False，不能抛
        w = normalize(str(word))
        if not w:
            return False
        for a in [self.name] + self.aliases:
            if normalize(a) == w:
                return True
        return False

    def __repr__(self):
        if self.level:
            return f"Capability({self.name!r}, {self.kind}, {self.value}/{self.limit})"
        return f"Capability({self.name!r}, {self.kind})"


class CapabilityRegistry:
    """能力表：管理所有注册的能力，负责查找和分发。

    用法：
        reg = CapabilityRegistry()
        reg.register(Capability("音量", ..., targets=["windows_volume"]))
        reg.register(Capability("郊狼强度A", limit=60, risk=RISK_GUARDED,
                                confirm_above=30, targets=["coyote_a"]))
        cap = reg.find("大一点")          # 找一个能「变大」的能力
    """

    def __init__(self):
        self._caps = {}
        self._order = []          # 保持注册顺序，用于"唯一匹配"判断

    def register(self, cap):
        self._caps[cap.name] = cap
        if cap.name not in self._order:
            self._order.append(cap.name)
        return cap

    def get(self, name):
        return self._caps.get(name)

    def all(self):
        return [self._caps[n] for n in self._order]

    def find_by_name(self, word):
        """按名称/别名精确找。"""
        for cap in self.all():
            if cap.matches(word):
                return cap
        return None

    def find_scalars(self):
        """所有连续量能力（用于「大一点」这种没指名的情况）。"""
        return [c for c in self.all() if c.kind == CAP_SCALAR]

    def __len__(self):
        return len(self._caps)

    def describe(self):
        """给 --check / 调试用的一行摘要。"""
        if not self._caps:
            return "（空）"
        parts = []
        for c in self.all():
            if c.level:
                parts.append(f"{c.name}={c.value}/{c.limit}")
            else:
                parts.append(c.name)
        return " · ".join(parts)


# 全局能力表。启动时由 _init_capabilities() 填充。
CAPS = CapabilityRegistry()


def _init_capabilities(apps=None):
    """从配置 + 内置默认，构建能力表。

    现在只有音量是真实可执行的；其它能力先声明结构，等执行器接上再做。
    没接执行器的能力**不会**出现在可执行列表里，避免「说了没反应」。
    """
    CAPS._caps.clear()
    CAPS._order.clear()

    # ① 音量：已有真实执行器（act_set_volume）
    #
    # trigger_words 决定「含糊说法」能不能落到音量上。
    # 没有它的话，「打开西罗百版」（语音听错希沃白板）会因为
    # 「表里只有音量这一个 scalar」被误判成「音量设为100」。
    # 只收**明确指向音量**的词，不收「大」「小」这种单字。
    _vol_cap = CAPS.register(Capability(
        "音量", kind=CAP_SCALAR,
        value=SAFE_VOLUME, limit=100, min_value=0,
        targets=["windows_volume"],
        aliases=["声音", "音量大小", "响度"],
        trigger_words=[
            "音量", "声音", "响度",
            "调大音量", "调小音量", "音量调大", "音量调小",
            "声音调大", "声音调小", "调大声音", "调小声音",
            "大一点", "小一点", "大点声", "小点声",
            "大声点", "小声点", "大声一点", "小声一点",
            "声音大", "声音小", "音量大", "音量小",
        ],
        risk=RISK_SAFE))

    # ★ 单一数据源：把上面这个能力的 level 换成 actions._volume_state 的**同一个对象**。
    #
    # 为什么必须这么做（拆分时发现的真实缺陷）：
    #   Capability 构造时会 new 一个自己的 ScalarLevel，
    #   而 act_set_volume() 改的是 actions._volume_state —— 两个互不相干的对象。
    #   结果是：调完音量，能力表读到的还是旧值（测试抓到过：设成 60 后读到 50）。
    #   让它们指向同一实例，谁改都同步。
    #
    # 用延迟 import 避开 capabilities ↔ actions 的循环依赖
    # （actions 在模块顶部 import capabilities 拿 _emit_maker）。
    try:
        from voicecore import actions as _actions_mod
        _shared = getattr(_actions_mod, "_volume_state", None)
        if _shared is not None:
            _vol_cap.level = _shared
    except Exception:
        pass

    # ② 以下是**占位声明**：结构先立起来，等对应执行器做好再启用。
    #    故意不注册进 CAPS，避免用户说了却没有任何效果。

    return CAPS


def _placeholder_capabilities():
    """未来要接的设备，按这个格式声明（现在不启用）。

    这段代码的作用是「把设计写进代码」，让后来者知道该怎么加：

        郊狼强度（需硬件）：
            Capability("郊狼强度A", CAP_SCALAR, limit=60, min_value=0,
                       targets=["coyote_a"], aliases=["强度A", "左边"],
                       risk=RISK_GUARDED, confirm_above=30)

        智能家居灯（需网关）：
            Capability("灯", CAP_SCALAR, limit=100, min_value=0,
                       targets=["ha_light"], aliases=["灯光", "台灯"],
                       risk=RISK_SAFE)

        锁门（危险，每次确认）：
            Capability("门锁", kind=CAP_BOOL, targets=["ha_lock"],
                       aliases=["门"], risk=RISK_DANGER)

    接执行器时只需：
        1) 在上面加一行 register
        2) 在 EXECUTORS 里加一个函数
    """
    return []


# 执行器表：能力 → 真正干活的函数
# 现在只有音量是真的。以后加郊狼/灯/门锁，在这里注册即可。
def _exec_volume(op, value, dry=False):
    """音量执行器。参数是 (op, 数值)，返回 (ok, msg)。"""
    return act_set_volume(value, dry, op=op)

# 执行器：延迟 import actions，避免 actions <-> capabilities 循环导入
def _exec_volume(op, value, dry=False):
    from voicecore.actions import act_set_volume
    return act_set_volume(value, dry, op=op)


EXECUTORS = {
    "windows_volume": _exec_volume,
}


def apply_capability(cap, op, amount=None, dry=False, emit=None, force=False):
    """对一个能力执行操作，返回 (ok, msg)。

    这是「能力 → 执行器」的分发点。三层保护都在这里：
      ① 范围：交给 ScalarLevel，越界自动截断
      ② 危险确认：needs_confirm() 命中且没 force → 拒绝
      ③ 执行器缺失：明确报错，不静默

    op/amount 的语义：
      · op="set"                amount=None → 设为能力当前值（无操作），
                                amount=N    → 设为 N
      · op="increase"/"decrease" amount=None → 走「一步」（limit 的 10%）
                                 amount=N    → ±N
    相对量一定先由 cap.level.can() 折成绝对值再交给执行器，
    执行器不需要知道当前值，也不需要自己算加减（和 act_set_volume 的约定一致）。
    """
    out = _emit_maker(emit)

    if cap.kind != CAP_SCALAR:
        return False, f"{cap.name} 不是连续量，暂不支持此操作"

    # 试算目标值（同时完成 ①② 两步的前置检查）
    try:
        target = cap.level.can(op, amount)
    except (ValueError, TypeError) as e:
        return False, f"{cap.name}：{e}"

    # ② 危险确认
    if not force and cap.needs_confirm(target):
        return False, (f"{cap.name} 要调到 {target}，超过安全阈值 "
                       f"{cap.confirm_above}，需要确认（加 force=True 放行）")

    # ③ 找执行器：显式区分「一个都没有」和「只接上了一部分」，
    #    后者不能让用户以为全成功了——那是最糟的静默失败。
    missing = [t for t in cap.targets if t not in EXECUTORS]
    fns = [EXECUTORS[t] for t in cap.targets if t in EXECUTORS]
    if not fns:
        return False, f"{cap.name} 还没有接执行器（targets={cap.targets}）"

    # ① 执行（绝对目标值；ScalarLevel 负责截断）
    results = []
    ok_all = True
    for fn in fns:
        try:
            ok, msg = fn(op, target, dry=dry)
        except Exception as e:
            ok, msg = False, f"执行器异常：{e}"
        if ok:
            cap.level.apply(op, amount)
        else:
            ok_all = False
        results.append(msg)
        out(f"  [{cap.name}] {'OK' if ok else 'XX'} {msg}")

    if missing:
        ok_all = False
        msg_miss = f"以下执行器没接上：{missing}"
        results.append(msg_miss)
        out(f"  [{cap.name}] XX {msg_miss}")

    return ok_all, "；".join(results)


# ================================================================ 意图解析

# 单字/双字缩写只在**整句都等于它**或它单独成词时才算数，
# 否则「声音大一点」里的「大」会被当成独立指令，「音量再大」也会误判。
_REL_UP_WORDS = ["大一点", "大点", "大些", "大声点", "大声些", "大",
                 "调大", "变大", "加大", "增大", "提高", "提升", "升高",
                 "响一点", "响点", "响些",
                 "高一点", "高点", "高些", "高一些",
                 "多一点", "多点", "多些", "多一些", "加一点", "加点"]
_REL_DOWN_WORDS = ["小一点", "小点", "小些", "小声点", "小声些",
                   "调小", "变小", "减小", "降低", "下降", "减少", "减一点", "减点",
                   "降一点", "降点", "降些", "降一些",
                   "轻一点", "轻点", "低一点", "低点", "低些", "低一些",
                   "少一点", "少点", "少些", "少一些"]
# 「调到」类前缀：带数字时才是绝对值，不带数字就是相对（「音量调大」）
_SET_PREFIXES = ["调到", "调成", "调为", "调整到", "调整成", "设为", "设成",
                 "设置到", "设置成", "设置", "放到", "改成", "改到", "切到",
                 "到", "为", "是", "成"]
# 数字后面允许跟的单位（会先去掉）。「百分之30」是一整个量词，必须整体去掉，
# 不能只去「分贝」——否则「百分之30」会被读成 100。
_NUM_SUFFIXES = ["百分之", "百分", "%", "％", "分贝", "percent"]

_NUM_RE = re.compile(r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_number(s):
    """把「七十」「一百」「七十五」这类中文数字转成 int；认不出返回 None。

    只覆盖 0~100 这一档——能力的量程就是 0~limit（最多 100），
    再大的数字对「音量调到 150」这种输入没有意义，本来也会被截断。
    """
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if "百" in s:
        head, _, tail = s.partition("百")
        h = 1 if not head else _CN_DIGITS.get(head)
        if h is None:
            return None
        t = _cn_number(tail) if tail else 0
        return None if t is None else h * 100 + t
    if "十" in s:
        head, _, tail = s.partition("十")
        h = 1 if not head else _CN_DIGITS.get(head)
        if h is None:
            return None
        t = _CN_DIGITS.get(tail, 0) if tail else 0
        return h * 10 + t
    if len(s) == 1:
        return _CN_DIGITS.get(s)
    # 「七五」这种逐位念的（少见，但语音识别会出）
    if all(ch in _CN_DIGITS for ch in s):
        val = 0
        for ch in s:
            val = val * 10 + _CN_DIGITS[ch]
        return val
    return None


def _parse_amount(digits):
    """数字串 → int；不合法返回 None。"""
    try:
        return int(round(float(digits)))
    except (TypeError, ValueError):
        return _cn_number(digits)


def _find_rel_word(rest, words):
    """在剩下的文字里找方向词，返回 (词, 剩余文字) 或 (None, rest)。

    长词优先（「大一点」要先于「大」），命中后把该词从 rest 里挖掉，
    这样「音量调大一点」能同时拿到「调大」和「一点」，不会互相打架。
    """
    for w in sorted(words, key=len, reverse=True):
        if w and w in rest:
            return w, rest.replace(w, "", 1)
    return None, rest


def parse_capability_intent(text):
    """把一句话里的**操作意图**解析出来，不带任何设备知识。

    返回 (op, amount, cap_word)：
      · op         "set" / "increase" / "decrease" / None（无法判断）
      · amount     set→目标值；increase/decrease→步长；None→交给 ScalarLevel 走「一步」
      · cap_word   去掉操作词后剩下的、可能指向能力名的那段文字（纯数字则为 ""）

    例子：
      「音量调大」        → ("increase", None, "音量")
      「声音大一点」      → ("increase", None, "声音")
      「音量调到 70」     → ("set", 70, "音量")
      「音量 70」         → ("set", 70, "音量")
      「音量加 5」        → ("increase", 5, "音量")
      「大一点」          → ("increase", None, "")        ← 没主语，由调用方决定
      「打开记事本」      → (None, None, "打开记事本")
    """
    raw = normalize(text)
    if not raw:
        return None, None, ""

    # ⓪ 先剥掉单位（「百分之」「%」「分贝」）。
    #    「音量调到百分之30」里的「百分」如果留着，会被方向词/前缀误吃，
    #    也必须在下游 ④ 的纯数字解析之前就不存在，否则「百分之30」读成 100。
    for suf in _NUM_SUFFIXES:
        raw = raw.replace(suf, "")

    # ①② 先处理「加N / 减N」这种带明确方向的相对量（「音量加10」）。
    #     要放在数字提取之前，否则「音量加10」会被当成 set 10。
    for pat, op in ((r"加", "increase"), (r"减", "decrease"),
                    (r"增大", "increase"), (r"减小", "decrease"),
                    (r"增加", "increase"), (r"减少", "decrease"),
                    (r"提升", "increase"), (r"提高", "increase"),
                    (r"拉高", "increase"), (r"压低", "decrease"),
                    (r"调高", "increase"), (r"调低", "decrease")):
        m = re.search(pat + r"(\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)$", raw)
        if m:
            amt = _parse_amount(m.group(1))
            if amt is not None and amt > 0:
                return op, amt, raw[:m.start()]

    # ③ 方向词（长词优先）
    hit, rest = _find_rel_word(raw, _REL_UP_WORDS)
    if hit:
        # 「音量调大5」这种：方向词 + 尾随数字 = 步长
        m = re.search(r"(\d+(?:\.\d+)?)$", rest)
        if m:
            amt = _parse_amount(m.group(1))
            if amt is not None and amt > 0:
                return "increase", amt, rest[:m.start()]
        return "increase", None, rest
    hit, rest = _find_rel_word(raw, _REL_DOWN_WORDS)
    if hit:
        m = re.search(r"(\d+(?:\.\d+)?)$", rest)
        if m:
            amt = _parse_amount(m.group(1))
            if amt is not None and amt > 0:
                return "decrease", amt, rest[:m.start()]
        return "decrease", None, rest

    # ④ 绝对值：先去掉「调到 / 设为」这类前缀，再找数字
    rest = raw
    for p in sorted(_SET_PREFIXES, key=len, reverse=True):
        if p in rest:
            rest = rest.replace(p, "", 1)
            break
    m = _NUM_RE.search(rest)
    if m:
        amt = _parse_amount(m.group(0))
        if amt is not None:
            word = (rest[:m.start()] + rest[m.end():])
            return "set", amt, word

    # ⑤ 纯点名、没有任何量（「音量」）→ 没有可执行操作，交给下游
    return None, None, raw


def _guess_sole_scalar(reg=None):
    """没点名目标时：能力表里只有一个连续量能力，就认为是它。

    这是「大一点」能落到音量上的唯一依据。有两个以上（音量 + 灯）时
    无法判断，**必须**返回 None 让用户说清楚——瞎猜是最糟的失败模式。
    """
    reg = CAPS if reg is None else reg
    scalars = reg.find_scalars()
    return scalars[0] if len(scalars) == 1 else None


def match_capability(text, reg=None):
    """Tier 1.25：把一句话匹配成 (cap, op, amount, reason)。匹配不上返回 None。

    只返回**能做且该做**的事。

    核心规则（防止误触发）：
      ① 点名了能力（「音量调大」「声音大一点」）→ 直接接，但要同时有操作意图
      ② 没点名，但有操作意图（「大一点」）→ 只有当**唯一那个 scalar 能力
         的 trigger_words 出现在句子里**时才接
      ③ 其余一律返回 None，交给 Tier 1.5 剧本或下游

    为什么 ② 要这么严（真实事故）：
      语音把「打开希沃白板」听成「打开西罗百版」，句子里既没有「音量」
      也没有「大/小」，如果只看「表里只有一个 scalar」就落到音量，
      会执行成「音量设为 100」。演讲现场音量突然拉满是灾难，
      比「没反应」糟得多。所以宁可落在剧本层报「没匹配到」，
      也不能靠「唯一候选」去猜。

    reg 传 None 才用全局 CAPS；显式传一个（哪怕是空的）Registry 就用它，
    不能再偷偷退回全局表——那会让「空表」的语义变成「有内容」。
    """
    reg = CAPS if reg is None else reg
    if len(reg) == 0:
        return None

    op, amount, word = parse_capability_intent(text)
    cap = None
    if word:
        cap = reg.find_by_name(word)

    # 名字包含匹配（「把音量调大」→ 剩下的「把音量」里含「音量」）。
    # 要求能力名至少 2 个字，避免「灯」这种单字能力误吞整句话；
    # 但**整句剩下的字恰好就是这个单字能力名**时（「灯调到30」），
    # 上面 find_by_name 已经精确命中，这里不需要再管。
    if cap is None and word:
        for c in reg.all():
            nm = normalize(c.name)
            if len(nm) >= 2 and nm in word:
                cap = c
                break

    if cap is None:
        if op is None:
            return None                     # 没意图也没目标 → 不插手

        # ---- 未指名 + 有意图：必须证明这句话确实在说某个能力 ----
        cands = [c for c in reg.find_scalars() if c.has_trigger(text)]
        if len(cands) == 1:
            cap = cands[0]
            how = f"未指名，句中含「{cap.name}」的触发词"
        elif len(cands) > 1:
            # 多个能力的触发词都出现，无法判断目标 → 不猜
            return None
        else:
            # 句子里没有任何能力的触发词 → 绝不靠「唯一候选」猜测
            return None
    else:
        how = f"匹配能力「{cap.name}」"
        if op is None:
            return None                     # 点了名但没说要干嘛（如「音量」）→ 交给剧本

    if cap.kind != CAP_SCALAR:
        return None
    if not any(t in EXECUTORS for t in cap.targets):
        return None                         # 没接执行器的能力不拦路

    detail = {"set": f"设为 {amount}",
              "increase": ("+%s" % amount) if amount is not None else "调大一步",
              "decrease": ("-%s" % amount) if amount is not None else "调小一步"}[op]
    return cap, op, amount, f"{how}，{detail}"
