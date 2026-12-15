# -*- coding: utf-8 -*-
"""
能力表（执行器抽象层）+ Tier 1.25 能力路由的测试。

全部用 dry=True 或临时注册在**局部** Registry 上的假能力，
不会真的调音量、不会启动任何软件、不会碰任何硬件。

覆盖：
  · Capability 构造 / 默认值 / limit 只读 / value 只读视图
  · Capability.matches（名称、别名、归一化）
  · CapabilityRegistry 注册 / 按名查找 / 按别名查找 / 顺序 / describe
  · find_scalars
  · apply_capability 三种 op（set / increase / decrease）
  · 超出范围被截断（上限、下限）
  · needs_confirm（RISK_GUARDED 超阈值拒绝，force=True 放行；RISK_DANGER）
  · 执行器缺失（targets=["nonexistent"]）/ 部分缺失
  · dry=True 不碰真实硬件
  · 意图解析 parse_capability_intent
  · match_capability 的「不瞎猜」原则
  · Tier 1.25 接进 route()：能力和剧本两套路径都通，且互不破坏
  · --check 里有能力表一行

运行：  .venv\\Scripts\\python.exe _test_capability.py
"""
import io
import os
import sys

# 中文输出需要 UTF-8（Windows 控制台默认 GBK 会炸）
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import launcher as L  # noqa: E402

PASSED = []
FAILED = []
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


def readonly(obj, attr):
    """给只读属性赋值必须抛 AttributeError。"""
    try:
        setattr(obj, attr, 1)
    except AttributeError:
        return True
    except Exception:
        return False
    return False


# ======================================================================
# 1. Capability 构造
# ======================================================================
section("[1] Capability 构造")

c = L.Capability("测试音量", value=30, limit=100, min_value=0,
                 targets=["windows_volume"], aliases=["声音", "响度"])
print(f"    {c!r}")
print(f"    name={c.name!r} kind={c.kind!r} value={c.value} limit={c.limit} "
      f"min={c.level.min_value} targets={c.targets} aliases={c.aliases}")

check("[1] name 正确", c.name == "测试音量")
check("[1] 默认 kind 是 scalar", c.kind == L.CAP_SCALAR, f"实际 {c.kind!r}")
check("[1] 默认 risk 是 safe", c.risk == L.RISK_SAFE, f"实际 {c.risk!r}")
check("[1] value 读出来等于构造值", c.value == 30, f"实际 {c.value}")
check("[1] limit 读出来等于构造值", c.limit == 100, f"实际 {c.limit}")
check("[1] min_value 落到 level 上", c.level.min_value == 0)
check("[1] targets 是 list", isinstance(c.targets, list) and c.targets == ["windows_volume"])
check("[1] aliases 是 list", isinstance(c.aliases, list) and c.aliases == ["声音", "响度"])
check("[1] scalar 有 level 对象", c.level is not None)
check("[1] repr 里带 30/100", "30/100" in repr(c), repr(c))

# targets / aliases 传 None 不能炸，且不能是同一个 list 被共享
c_empty = L.Capability("空")
check("[1] 不传 targets 得到空列表", c_empty.targets == [])
check("[1] 不传 aliases 得到空列表", c_empty.aliases == [])
check("[1] 两个能力的 targets 不共享同一个 list",
      c_empty.targets is not c.targets)

# 非 scalar 能力没有 level
c_bool = L.Capability("门锁", kind=L.CAP_BOOL, targets=["ha_lock"],
                      risk=L.RISK_DANGER)
check("[1] 非 scalar 的 level 是 None", c_bool.level is None)
check("[1] 非 scalar 的 value 是 0", c_bool.value == 0, f"实际 {c_bool.value}")
check("[1] 非 scalar 的 limit 是 0", c_bool.limit == 0, f"实际 {c_bool.limit}")

# 初始值越界时应被截断到范围里
c_hi = L.Capability("越界", value=999, limit=100, min_value=0)
check("[1] 构造时超上限被截断到 limit", c_hi.value == 100, f"实际 {c_hi.value}")
c_lo = L.Capability("越界低", value=-5, limit=100, min_value=0)
check("[1] 构造时低于下限被截断到 min", c_lo.value == 0, f"实际 {c_lo.value}")

# limit < min_value 是配置错误，必须当场报错，不能默默截断
try:
    L.Capability("坏配置", limit=10, min_value=50)
    bad_raised = False
except ValueError:
    bad_raised = True
check("[1] limit < min_value 时构造抛 ValueError", bad_raised)

# ======================================================================
# 2. limit 只读
# ======================================================================
section("[2] limit 只读（控制侧不能改上限）")

print(f"    limit = {c.limit}，尝试 c.limit = 999 ...")
check("[2] Capability.limit 只读（赋值抛 AttributeError）", readonly(c, "limit"))
check("[2] 只读失败后 limit 仍是 100", c.limit == 100, f"实际 {c.limit}")

print(f"    level.limit = {c.level.limit}，尝试 level.limit = 999 ...")
check("[2] level.limit 只读", readonly(c.level, "limit"))
check("[2] 只读失败后 level.limit 仍是 100", c.level.limit == 100)

# Capability.value 也是只读视图：控制侧不能直接写能力值，
# 只能通过 apply_capability → level.apply 改（和 _volume_state 同一套规矩）。
check("[2] Capability.value 只读（赋值抛 AttributeError）", readonly(c, "value"))
check("[2] 只读失败后 value 仍是 30", c.value == 30, f"实际 {c.value}")
check("[2] 想改值只能改底层 level（能力侧特权）",
      readonly(c.level, "limit") and c.level.value == 30)

# level.value 可写（执行器/能力侧自己用），但同样被截断
c.level.value = 999
check("[2] 写 level.value 越界会被截断", c.level.value == 100, f"实际 {c.level.value}")
check("[2] 能力 value 跟着 level 走", c.value == 100, f"实际 {c.value}")
c.level.value = 40
check("[2] level.value 正常赋值", c.value == 40, f"实际 {c.value}")

# ======================================================================
# 3. matches（名称 / 别名）
# ======================================================================
section("[3] Capability.matches（名称 / 别名 / 归一化）")

check("[3] 名称匹配", c.matches("测试音量") is True)
check("[3] 别名匹配「声音」", c.matches("声音") is True)
check("[3] 别名匹配「响度」", c.matches("响度") is True)
check("[3] 无关词不匹配", c.matches("亮度") is False)
check("[3] 空串不匹配", c.matches("") is False)
check("[3] None 不匹配", c.matches(None) is False)
# normalize 会去掉标点空格并转小写
check("[3] 带空格和标点也能匹配", c.matches(" 声 音。") is True)
check("[3] 返回 bool 而不是 None", isinstance(c.matches("声音"), bool))

c_en = L.Capability("Light", aliases=["Lamp"])
check("[3] 英文能力名大小写不敏感", c_en.matches("light") is True)
check("[3] 英文别名大小写不敏感", c_en.matches("LAMP") is True)

# ======================================================================
# 4. CapabilityRegistry 注册 / 查找
# ======================================================================
section("[4] CapabilityRegistry 注册 / 查找")

reg = L.CapabilityRegistry()
check("[4] 新建 Registry 长度为 0", len(reg) == 0)
check("[4] 空表 all() 是空列表", reg.all() == [])
check("[4] 空表 describe() 是「（空）」", reg.describe() == "（空）", reg.describe())

a = reg.register(L.Capability("音量", value=50, targets=["windows_volume"],
                              aliases=["声音", "响度"]))
b = reg.register(L.Capability("灯", value=0, targets=["ha_light"],
                              aliases=["灯光", "台灯"]))
d = reg.register(L.Capability("门锁", kind=L.CAP_BOOL, targets=["ha_lock"],
                              risk=L.RISK_DANGER))

check("[4] register 返回能力本身", a is reg.get("音量"))
check("[4] 注册 3 个后长度为 3", len(reg) == 3, f"实际 {len(reg)}")
check("[4] all() 保持注册顺序", [x.name for x in reg.all()] == ["音量", "灯", "门锁"],
      f"实际 {[x.name for x in reg.all()]}")
check("[4] get() 按名取到", reg.get("灯") is b)
check("[4] get() 取不存在的返回 None", reg.get("不存在") is None)

# 按名查找
check("[4] find_by_name 按名称找到", reg.find_by_name("音量") is a)
# 按别名查找
check("[4] find_by_name 按别名「声音」找到", reg.find_by_name("声音") is a)
check("[4] find_by_name 按别名「台灯」找到", reg.find_by_name("台灯") is b)
check("[4] find_by_name 找不到返回 None", reg.find_by_name("亮度") is None,)

# 重复注册同名：替换内容但不改变顺序位置（不能把顺序搞乱）
a2 = L.Capability("音量", value=20, targets=["windows_volume"], aliases=["声音"])
reg.register(a2)
check("[4] 重复注册同名后长度不变", len(reg) == 3, f"实际 {len(reg)}")
check("[4] 重复注册后 get 拿到新对象", reg.get("音量") is a2)
check("[4] 重复注册不改变顺序", [x.name for x in reg.all()] == ["音量", "灯", "门锁"])
# 还原，后面的用例用 a
reg.register(a)

# describe 的格式
desc = reg.describe()
print(f"    describe() = {desc!r}")
check("[4] describe 含 scalar 的 值/上限", "音量=50/100" in desc, desc)
check("[4] describe 非 scalar 只列名字", "门锁" in desc and "门锁=" not in desc, desc)
check("[4] describe 用 · 分隔", " · " in desc, desc)

# ======================================================================
# 5. find_scalars
# ======================================================================
section("[5] find_scalars")

scalars = reg.find_scalars()
names = [x.name for x in scalars]
print(f"    find_scalars() -> {names}")
check("[5] 只返回 scalar（不含门锁）", "门锁" not in names, f"实际 {names}")
check("[5] 含音量和灯", names == ["音量", "灯"], f"实际 {names}")
check("[5] 返回的是 list", isinstance(scalars, list))
check("[5] 空表 find_scalars 为空", L.CapabilityRegistry().find_scalars() == [])

# ======================================================================
# 6. apply_capability 三种 op
# ======================================================================
section("[6] apply_capability：set / increase / decrease")

# 用**局部** Registry 上的假能力 + 临时执行器，绝不碰真实音量
CALLS = []


def fake_light_exec(op, value, dry=False):
    CALLS.append((op, value, dry))
    return True, f"[fake] 灯设为 {value}"


"ha_light_test" in L.EXECUTORS or L.EXECUTORS.__setitem__("ha_light_test", fake_light_exec)

light = L.Capability("灯", value=30, limit=100, min_value=0,
                     targets=["ha_light_test"])

# --- set
CALLS.clear()
ok, msg = L.apply_capability(light, "set", 70, dry=True)
print(f"    set 70   -> ok={ok} msg={msg!r} \n               值={light.value} 调用={CALLS}")
check("[6] set 返回 ok", ok is True, msg)
check("[6] set 后值为 70", light.value == 70, f"实际 {light.value}")
check("[6] set 传给执行器的是绝对值 70", CALLS == [("set", 70, True)], f"实际 {CALLS}")

# --- increase（带步长）
CALLS.clear()
ok, msg = L.apply_capability(light, "increase", 10, dry=True)
print(f"    increase 10 -> ok={ok} msg={msg!r} 值={light.value} 调用={CALLS}")
check("[6] increase 返回 ok", ok is True, msg)
check("[6] increase 10 从 70 变 80", light.value == 80, f"实际 {light.value}")
check("[6] increase 传执行器的是算好的绝对值 80",
      CALLS == [("increase", 80, True)], f"实际 {CALLS}")

# --- decrease（带步长）
CALLS.clear()
ok, msg = L.apply_capability(light, "decrease", 25, dry=True)
print(f"    decrease 25 -> ok={ok} msg={msg!r} 值={light.value} 调用={CALLS}")
check("[6] decrease 返回 ok", ok is True, msg)
check("[6] decrease 25 从 80 变 55", light.value == 55, f"实际 {light.value}")
check("[6] decrease 传执行器的是算好的绝对值 55",
      CALLS == [("decrease", 55, True)], f"实际 {CALLS}")

# --- 不带 amount 的相对量：走「一步」= limit 的 10%
light.level.value = 50
CALLS.clear()
ok, msg = L.apply_capability(light, "increase", None, dry=True)
print(f"    increase None -> ok={ok} msg={msg!r} 值={light.value}")
check("[6] 不给步长的 increase 走一步 +10", light.value == 60, f"实际 {light.value}")

light.level.value = 50
ok, msg = L.apply_capability(light, "decrease", None, dry=True)
check("[6] 不给步长的 decrease 走一步 -10", light.value == 40, f"实际 {light.value}")

# --- 未知 op 必须报错，不能静默成功
light.level.value = 50
ok, msg = L.apply_capability(light, "increase_forever", 5, dry=True)
print(f"    未知 op -> ok={ok} msg={msg!r}")
check("[6] 未知 op 返回失败", ok is False, msg)
check("[6] 未知 op 时值没变", light.value == 50, f"实际 {light.value}")

# ======================================================================
# 7. 超范围截断
# ======================================================================
section("[7] 超出范围被截断")

light.level.value = 95
CALLS.clear()
ok, msg = L.apply_capability(light, "increase", 50, dry=True)
print(f"    increase 50 从 95 -> {light.value}（上限 100）")
check("[7] 上限方向截断到 100", light.value == 100, f"实际 {light.value}")
check("[7] 截断后仍算成功", ok is True, msg)
check("[7] 传给执行器的是截断后的 100",
      CALLS[-1] == ("increase", 100, True), f"实际 {CALLS}")

light.level.value = 5
ok, msg = L.apply_capability(light, "decrease", 50, dry=True)
print(f"    decrease 50 从 5 -> {light.value}（下限 0）")
check("[7] 下限方向截断到 0", light.value == 0, f"实际 {light.value}")

light.level.value = 50
ok, msg = L.apply_capability(light, "set", 999, dry=True)
print(f"    set 999 -> {light.value}")
check("[7] set 超上限截断到 100", light.value == 100, f"实际 {light.value}")

light.level.value = 50
ok, msg = L.apply_capability(light, "set", -20, dry=True)
check("[7] set 负值截断到 0", light.value == 0, f"实际 {light.value}")

# limit 不可被越过的根本保证：直接写 value 也会被截断
light.level.value = 500
check("[7] 直接写 value 也越不过上限", light.value == 100, f"实际 {light.value}")

# 自定义 limit（郊狼 60）同样生效
coyote = L.Capability("郊狼强度A", value=0, limit=60, min_value=0,
                      targets=["ha_light_test"], risk=L.RISK_GUARDED,
                      confirm_above=30)
coyote.level.value = 999
check("[7] 自定义 limit=60 生效", coyote.value == 60, f"实际 {coyote.value}")

# ======================================================================
# 8. needs_confirm
# ======================================================================
section("[8] needs_confirm + apply_capability 的 force")

guarded = L.Capability("郊狼强度A", value=0, limit=60, min_value=0,
                       targets=["ha_light_test"], risk=L.RISK_GUARDED,
                       confirm_above=30)

check("[8] GUARDED 在阈值内不确认", guarded.needs_confirm(30) is False)
check("[8] GUARDED 正好等于阈值不确认", guarded.needs_confirm(30) is False)
check("[8] GUARDED 超过阈值要确认", guarded.needs_confirm(31) is True)
check("[8] GUARDED 低值不确认", guarded.needs_confirm(0) is False)

danger = L.Capability("门锁", kind=L.CAP_BOOL, targets=["ha_lock"],
                      risk=L.RISK_DANGER)
check("[8] DANGER 每次都确认（值 1）", danger.needs_confirm(1) is True)
check("[8] DANGER 每次都确认（值 0）", danger.needs_confirm(0) is True)

safe = L.Capability("音量", risk=L.RISK_SAFE)
check("[8] SAFE 永不确认", safe.needs_confirm(100) is False)

# confirm_below：低于阈值也要确认（例如「音量调到 0 就听不见了」）
below = L.Capability("音量", risk=L.RISK_GUARDED, confirm_below=10)
check("[8] confirm_below 命中要确认", below.needs_confirm(5) is True)
check("[8] confirm_below 未命中不确认", below.needs_confirm(50) is False)

# 核心：超阈值时 apply_capability 必须**拒绝**，且状态不变、执行器没被调用
guarded.level.value = 10
CALLS.clear()
ok, msg = L.apply_capability(guarded, "set", 50, dry=True)
print(f"    set 50（阈值 30，无 force）-> ok={ok} msg={msg!r} 值={guarded.value}")
check("[8] 超阈值且无 force → 被拒绝", ok is False, msg)
check("[8] 拒绝时值没变", guarded.value == 10, f"实际 {guarded.value}")
check("[8] 拒绝时执行器一次都没被调用", CALLS == [], f"实际 {CALLS}")
check("[8] 拒绝消息里提到阈值 30", "30" in msg, msg)

# force=True 放行
CALLS.clear()
ok, msg = L.apply_capability(guarded, "set", 50, dry=True, force=True)
print(f"    set 50（阈值 30，force=True）-> ok={ok} msg={msg!r} 值={guarded.value}")
check("[8] force=True 放行", ok is True, msg)
check("[8] force 放行后值变成 50", guarded.value == 50, f"实际 {guarded.value}")
check("[8] force 放行后执行器被调用", CALLS == [("set", 50, True)], f"实际 {CALLS}")

# 阈值内不 force 也能过
CALLS.clear()
ok, msg = L.apply_capability(guarded, "set", 20, dry=True)
check("[8] 阈值内不需要 force", ok is True, msg)

# 相对量也要按「算出来的目标值」判断，而不是按增量判断
guarded.level.value = 25
ok, msg = L.apply_capability(guarded, "increase", 10, dry=True)   # 25+10=35 > 30
print(f"    increase 10（25→35，阈值 30）-> ok={ok} msg={msg!r}")
check("[8] 相对量按目标值判断是否确认（35 > 30 被拒）", ok is False, msg)
check("[8] 被拒后值仍是 25", guarded.value == 25, f"实际 {guarded.value}")

# ======================================================================
# 9. 执行器缺失
# ======================================================================
section("[9] 执行器缺失时报错")

ghost = L.Capability("幽灵设备", value=10, limit=100,
                     targets=["nonexistent"])
ok, msg = L.apply_capability(ghost, "set", 50, dry=True)
print(f"    无执行器 -> ok={ok} msg={msg!r}")
check("[9] 没有执行器时返回失败", ok is False, msg)
check("[9] 报错信息里点了能力名", "幽灵设备" in msg, msg)
check("[9] 报错信息里点了缺的 targets", "nonexistent" in msg, msg)
check("[9] 没有执行器时值不变", ghost.value == 10, f"实际 {ghost.value}")

# 部分缺失：一个接上了、一个没接 → 必须整体算失败，不能报成功
partial = L.Capability("双灯", value=0, limit=100,
                       targets=["ha_light_test", "nonexistent"])
CALLS.clear()
ok, msg = L.apply_capability(partial, "set", 40, dry=True)
print(f"    部分缺失 -> ok={ok} msg={msg!r}")
check("[9] 部分执行器缺失 → 整体返回失败", ok is False, msg)
check("[9] 部分缺失时已接上的执行器仍然被调用了",
      CALLS == [("set", 40, True)], f"实际 {CALLS}")
check("[9] 部分缺失时消息里报出了缺的那个", "nonexistent" in msg, msg)

# 两个执行器都接上 → 都执行
def fake_exec_b(op, value, dry=False):
    CALLS.append(("B", op, value, dry))
    return True, f"[fakeB] {value}"


L.EXECUTORS["ha_light_test_b"] = fake_exec_b
both = L.Capability("双灯2", value=0, limit=100,
                    targets=["ha_light_test", "ha_light_test_b"])
CALLS.clear()
ok, msg = L.apply_capability(both, "set", 55, dry=True)
print(f"    两个执行器 -> ok={ok} msg={msg!r} 调用={CALLS}")
check("[9] 两个执行器都成功", ok is True, msg)
check("[9] 两个执行器各被调用一次", len(CALLS) == 2, f"实际 {CALLS}")
# 第一个执行器记 3 元组 (op, value, dry)，第二个记 4 元组 (tag, op, value, dry)
check("[9] 第一个执行器收到 set/55/True",
      CALLS[0] == ("set", 55, True), f"实际 {CALLS[0]}")
check("[9] 第二个执行器收到 set/55/True",
      CALLS[1] == ("B", "set", 55, True), f"实际 {CALLS[1]}")

# 执行器自己抛异常 → 不能把异常漏给调用方
def boom_exec(op, value, dry=False):
    raise RuntimeError("硬件炸了")


L.EXECUTORS["ha_boom"] = boom_exec
boom = L.Capability("爆炸设备", value=10, limit=100, targets=["ha_boom"])
try:
    ok, msg = L.apply_capability(boom, "set", 50, dry=True)
    raised = False
except Exception as e:
    ok, msg, raised = False, str(e), True
print(f"    执行器抛异常 -> ok={ok} raised={raised} msg={msg!r}")
check("[9] 执行器异常被兜住，不往上抛", raised is False)
check("[9] 执行器异常时返回失败", ok is False, msg)
check("[9] 执行器异常时值没变", boom.value == 10, f"实际 {boom.value}")

# ======================================================================
# 10. dry=True 不碰真实硬件
# ======================================================================
section("[10] dry=True 不碰真实硬件")

print(f"    执行前真实音量 = {L._volume_state.value}")
L._init_capabilities()
vol = L.CAPS.get("音量")
check("[10] 能力表里的音量能力存在", vol is not None)

before = L._volume_state.value
ok, msg = L.apply_capability(vol, "set", 33, dry=True)
print(f"    dry set 33 -> ok={ok} msg={msg!r}")
check("[10] dry 执行成功", ok is True, msg)
check("[10] dry 消息带 [dry] 标记", "[dry]" in msg, msg)
check("[10] dry 只动逻辑状态（33）", L._volume_state.value == 33,
      f"实际 {L._volume_state.value}")
check("[10] dry 同步到了能力上", vol.value == 33, f"实际 {vol.value}")

# 关键：dry 下执行器拿到的是 dry=True，真实调硬件的那条路根本没走。
# 用假执行器记录 dry 参数来证明分发层没把 dry 丢掉。
CALLS.clear()
L.apply_capability(light, "set", 20, dry=True)
check("[10] 分发层把 dry=True 原样传给执行器", CALLS and CALLS[-1][2] is True,
      f"实际 {CALLS}")

# dry=False 但执行器是假的：确认参数是 False（用来对照上一项）
CALLS.clear()
L.apply_capability(light, "set", 20, dry=False)
check("[10] dry=False 时传给执行器的是 False",
      CALLS and CALLS[-1][2] is False, f"实际 {CALLS}")

# 整个 route 走 dry，也不能碰真实硬件（音量会变，但走的是 dry 分支）
L._init_capabilities()
L._volume_state.value = 50
apps = L.load_apps()
books = L.load_playbooks()
r = L.route("音量调到75", apps, books, dry=True, use_ai=False)
print(f"    route('音量调到75', dry=True) -> tier={r.tier} msg={r.message!r} "
      f"逻辑音量={L._volume_state.value}")
check("[10] route dry 下走 Tier 1.25", r.tier == 1.25, f"实际 {r.tier}")
check("[10] route dry 消息带 [dry]", "[dry]" in r.message, r.message)
check("[10] route dry 只改逻辑音量", L._volume_state.value == 75)

# 复位，避免影响后面的用例
L._init_capabilities()
L._volume_state.value = L.SAFE_VOLUME
L.EXECUTORS.pop("ha_light_test", None)
L.EXECUTORS.pop("ha_light_test_b", None)
L.EXECUTORS.pop("ha_boom", None)

# ======================================================================
# 11. 意图解析 parse_capability_intent
# ======================================================================
section("[11] parse_capability_intent（能力无关的意图解析）")

INTENT_CASES = [
    # (输入, 期望 op, 期望 amount, 期望 cap_word 说明)
    ("音量调大",       "increase", None, "音量"),
    ("声音大一点",      "increase", None, "声音"),
    ("大一点",         "increase", None, ""),
    ("大点声",         "increase", None, ""),
    ("音量调小",       "decrease", None, "音量"),
    ("声音小点",       "decrease", None, "声音"),
    ("音量降一点",      "decrease", None, "音量"),
    ("音量调到70",      "set",      70,   "音量"),
    ("音量 70",        "set",      70,   "音量"),
    ("音量70",         "set",      70,   "音量"),
    ("音量调到50",      "set",      50,   "音量"),
    ("音量设为百分之30",   "set",      30,   "音量"),
    ("音量调到百分之50",   "set",      50,   "音量"),
    ("音量加5",        "increase", 5,    "音量"),
    ("音量减10",       "decrease", 10,   "音量"),
    ("音量调到七十五",    "set",      75,   "音量"),
    ("音量到零",        "set",      0,    "音量"),
    ("音量调到999",      "set",      999,  "音量"),
]
for text, want_op, want_amt, want_word in INTENT_CASES:
    got_op, got_amt, got_word = L.parse_capability_intent(text)
    print(f"    {text!r:20} -> op={got_op!r:10} amount={got_amt!r:6} word={got_word!r}")
    check(f"[11] {text} 的 op 是 {want_op}", got_op == want_op, f"实际 {got_op!r}")
    check(f"[11] {text} 的 amount 是 {want_amt}", got_amt == want_amt, f"实际 {got_amt!r}")
    check(f"[11] {text} 的 cap_word 含「{want_word}」",
          want_word in (got_word or ""), f"实际 {got_word!r}")

# 没有意图的句子不能被误判
for text in ["打开记事本", "搜B站 周杰伦", "音量", "点击确定", ""]:
    got_op, got_amt, _w = L.parse_capability_intent(text)
    print(f"    {text!r:20} -> op={got_op!r}")
    check(f"[11] {text or '(空)'} 没有可执行操作", got_op is None, f"实际 {got_op!r}")

# 中文数字
check("[11] 中文数字「七十」= 70", L._cn_number("七十") == 70)
check("[11] 中文数字「一百」= 100", L._cn_number("一百") == 100)
check("[11] 中文数字「十」= 10", L._cn_number("十") == 10)
check("[11] 中文数字「七十五」= 75", L._cn_number("七十五") == 75)
check("[11] 中文数字「0」= 0", L._cn_number("零") == 0)
check("[11] 阿拉伯数字直通", L._cn_number("42") == 42)
check("[11] 认不出返回 None", L._cn_number("猫") is None)

# ======================================================================
# 12. match_capability 的不瞎猜原则
# ======================================================================
section("[12] match_capability")

L._init_capabilities()
hits = ["音量调大", "声音大一点", "音量调到70", "音量 70", "大一点", "大点声",
        "声音小点", "把音量调大", "响度调到60"]
for text in hits:
    got = L.match_capability(text)
    print(f"    {text!r:16} -> {got[3] if got else None}")
    check(f"[12] {text} 命中能力表", got is not None)
    if got:
        check(f"[12] {text} 命中的是音量", got[0].name == "音量", f"实际 {got[0].name}")
        check(f"[12] {text} 有 op", got[1] in ("set", "increase", "decrease"), got[1])

# 不该插手的句子
for text in ["打开记事本", "搜B站 周杰伦", "音量", "点击确定", ""]:
    got = L.match_capability(text)
    print(f"    {text!r:16} -> {got}")
    check(f"[12] {text or '(空)'} 不命中能力表（留给下游 Tier）", got is None, f"实际 {got}")

# 有多个 scalar 能力时，「大一点」不能瞎猜 —— 必须返回 None
# 注意：这里挂一个假执行器，否则「灯」因为没接执行器本来就不该被命中，
# 那测的就不是「目标唯一性」而是「执行器缺失」了。
def _fake_ha_light(op, value, dry=False):
    return True, f"[fake] 灯设为 {value}"


L.EXECUTORS["ha_light"] = _fake_ha_light

reg2 = L.CapabilityRegistry()
reg2.register(L.Capability("音量", value=50, targets=["windows_volume"],
                           aliases=["声音"]))
reg2.register(L.Capability("灯", value=0, targets=["ha_light"],
                           aliases=["灯光"]))
got = L.match_capability("大一点", reg2)
print(f"    两个 scalar 时说「大一点」-> {got}")
check("[12] 目标不唯一时不瞎猜（返回 None）", got is None, f"实际 {got}")

# 但点名了就能精确命中
got = L.match_capability("灯调到30", reg2)
print(f"    两个 scalar 时说「灯调到30」-> {got[3] if got else None}")
check("[12] 目标不唯一但点名了就命中", got is not None)
if got:
    check("[12] 命中「灯」", got[0].name == "灯", got[0].name)
    check("[12] op 是 set", got[1] == "set", got[1])
    check("[12] amount 是 30", got[2] == 30, got[2])
    check("[12] reason 里带能力名", "灯" in got[3], got[3])

# 单字能力名的别名也能命中
got = L.match_capability("灯光调到30", reg2)
print(f"    用别名「灯光」说「灯光调到30」-> {got[3] if got else None}")
check("[12] 单字能力的别名能命中", got is not None and got[0].name == "灯")

# 没接执行器的能力不拦路（说了没反应比不拦更糟）
L.EXECUTORS.pop("ha_light", None)
reg3 = L.CapabilityRegistry()
reg3.register(L.Capability("灯", value=0, targets=["ha_light"],
                           aliases=["灯光"]))
got = L.match_capability("灯调到30", reg3)
print(f"    能力没接执行器 -> {got}")
check("[12] 没有执行器的能力不拦路（返回 None）", got is None, f"实际 {got}")

# 空能力表时什么都不匹配
check("[12] 空能力表 match_capability 返回 None",
      L.match_capability("音量调大", L.CapabilityRegistry()) is None)

# ======================================================================
# 13. Tier 1.25 接进 route()
# ======================================================================
section("[13] Tier 1.25 在 route() 里生效，且不破坏 Tier 1.5 剧本")

L._init_capabilities()
apps = L.load_apps()
books = L.load_playbooks()

print(f"    剧本里的音量相关剧本：{[n for n in books if '音量' in n or n == '调音量']}")

CASES = [
    # (输入, 期望 tier, 期望 matched)
    ("音量调大",    1.25, "音量"),
    ("音量调到70",  1.25, "音量"),
    ("声音大一点",   1.25, "音量"),
    ("音量 70",    1.25, "音量"),
    # 下面这些必须**仍然是**剧本/应用/索引，能力表不能抢
    ("打开记事本",   1,    "记事本"),
    ("点击确定",    1.5,  "通用点击"),
    ("搜B站 周杰伦", 1.3,  None),
]
for text, want_tier, want_matched in CASES:
    L._volume_state.value = L.SAFE_VOLUME
    r = L.route(text, apps, books, dry=True, use_ai=False)
    print(f"    {text!r:14} -> tier={r.tier!r:6} matched={r.matched!r:10} ok={r.ok}")
    check(f"[13] {text} 走 Tier {want_tier}", r.tier == want_tier, f"实际 {r.tier}")
    if want_matched is not None:
        check(f"[13] {text} matched={want_matched}", r.matched == want_matched,
              f"实际 {r.matched!r}")

# 「音量」单独两个字：没说要干嘛，能力表不接，交给剧本（或报错），但不能崩
L._init_capabilities()
r = L.route("音量", apps, books, dry=True, use_ai=False)
print(f"    '音量' -> tier={r.tier!r} ok={r.ok}")
check("[13] 只说「音量」不会崩", isinstance(r.tier, (int, float, type(None))))

# 剧本「音量调大」仍然可以直接用（两条路都通，互不覆盖）
L._volume_state.value = 50
ok, msg = L.run_playbook("音量调大", books["音量调大"], {}, apps, dry=True)
print(f"    直接跑剧本「音量调大」-> ok={ok} msg={msg!r} 音量={L._volume_state.value}")
check("[13] 剧本「音量调大」仍然可用", ok is True, msg)
check("[13] 剧本把音量从 50 调到 60", L._volume_state.value == 60,
      f"实际 {L._volume_state.value}")

# 剧本身份没被改：触发词和步骤都还在
check("[13] 剧本「音量调大」的触发词还在",
      "大一点" in books["音量调大"].get("triggers", []))
check("[13] 剧本「音量调大」的动作还在",
      books["音量调大"]["steps"][0]["action"] == "set_volume")
check("[13] 四个音量剧本都在",
      all(n in books for n in ("调音量", "音量调大", "音量调小", "急停")))

# route 在没初始化能力表的情况下也要自己兜底（库调用方直接调 route 的场景）
L.CAPS._caps.clear()
L.CAPS._order.clear()
check("[13] 清空能力表后长度为 0", len(L.CAPS) == 0)
r = L.route("音量调到40", apps, books, dry=True, use_ai=False)
print(f"    清空后 route('音量调到40') -> tier={r.tier!r}")
check("[13] route 会自己初始化能力表（兜底）", r.tier == 1.25, f"实际 {r.tier}")
check("[13] 兜底初始化后能力表非空", len(L.CAPS) > 0)

# ======================================================================
# 14. _init_capabilities 的幂等性
# ======================================================================
section("[14] _init_capabilities 幂等")

L._init_capabilities()
n1 = len(L.CAPS)
L._init_capabilities()
L._init_capabilities()
n3 = len(L.CAPS)
print(f"    初始化 1 次 -> {n1} 项；再 3 次 -> {n3} 项；{L.CAPS.describe()!r}")
check("[14] 反复初始化不重复累积", n1 == n3, f"{n1} vs {n3}")
check("[14] 初始化后至少有音量能力", L.CAPS.get("音量") is not None)
check("[14] 能力表里只有接了执行器的能力",
      all(any(t in L.EXECUTORS for t in c.targets) for c in L.CAPS.all()),
      [c.name for c in L.CAPS.all()])
check("[14] 音量能力的 targets 指向 windows_volume",
      L.CAPS.get("音量").targets == ["windows_volume"])

# 占位能力不注册进 CAPS（说了没反应是最糟的失败模式）
check("[14] _placeholder_capabilities 返回空（现在不启用）",
      L._placeholder_capabilities() == [])
check("[14] 占位能力没被注册进 CAPS",
      L.CAPS.find_by_name("郊狼强度A") is None)

# ======================================================================
# 15. --check 里有能力表
# ======================================================================
section("[15] --check 显示能力表")

import contextlib  # noqa: E402

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    L.check_env()
out = buf.getvalue()
cap_lines = [ln for ln in out.splitlines() if "能力表" in ln]
print(f"    --check 里的能力表行：{cap_lines}")
check("[15] --check 输出了「能力表」这一行", len(cap_lines) == 1, f"实际 {cap_lines}")
if cap_lines:
    check("[15] 能力表行是 [OK]", "[OK]" in cap_lines[0], cap_lines[0])
    check("[15] 能力表行含 音量=.. /100 格式",
          "音量=" in cap_lines[0] and "/100" in cap_lines[0], cap_lines[0])

# 即使能力表被清空，--check 也要自动补上，不能打出「（空）」
L.CAPS._caps.clear()
L.CAPS._order.clear()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    L.check_env()
out2 = buf.getvalue()
cap_lines2 = [ln for ln in out2.splitlines() if "能力表" in ln]
print(f"    清空后 --check 的能力表行：{cap_lines2}")
check("[15] 能力表为空时 --check 自动重建", "音量=" in "".join(cap_lines2),
      f"实际 {cap_lines2}")

# ======================================================================
# 16. describe
# ======================================================================
section("[16] describe")

# 前面的用例改过全局音量状态，这里先归位再断言
L._volume_state.value = L.SAFE_VOLUME
L._init_capabilities()
desc = L.CAPS.describe()
print(f"    {desc!r}")
check("[16] describe 含 音量=50/100", "音量=50/100" in desc, desc)

L._volume_state.value = 73
L._init_capabilities()
# 注意：音量能力已与 actions._volume_state 共享同一个 ScalarLevel 对象
#（单一数据源），所以改 _volume_state 后重建能力表，describe 仍读到 73。
# 这是正确行为：音量是硬件真实状态，重建配置不该把它清空。
print(f"    重建后 {L.CAPS.describe()!r}")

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
sys.exit(0)
