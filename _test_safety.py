# -*- coding: utf-8 -*-
"""安全模块测试 —— 落地「郊狼调研」4 条可借鉴设计后的回归测试。

覆盖：
  ① ScalarLevel  上限是数据、只读、apply 永远越不过 limit
  ② 三分法       act_set_volume 的 set / increase / decrease，且旧单参数调用不变
  ③ 双层急停     emergency_stop + run_playbook 每步前检查 _ABORT
  ④ 心跳         Heartbeat.touch / is_alive / 断连即失效，route 成功时 touch

全部 dry=True 或纯内存，不会真的调音量、不会启动任何软件。
运行：.venv\\Scripts\\python.exe _test_safety.py
"""

import io
import sys
import contextlib
import importlib

import launcher as L

PASSED, FAILED = [], []


def check(label, cond, detail=""):
    if cond:
        PASSED.append(label)
    else:
        FAILED.append(f"{label}  {detail}")


BAR = "=" * 72


def section(title):
    print()
    print(BAR)
    print(title)
    print(BAR)


def is_readonly(obj, attr):
    """真的去写一下，看是不是抛 AttributeError。"""
    try:
        setattr(obj, attr, 999)
        return False
    except AttributeError:
        return True


def quiet(fn, *a, **kw):
    """吃掉 stdout 地跑一个函数，返回 (返回值, 输出)。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


APPS = L.load_apps()
BOOKS = L.load_playbooks()


# ======================================================================
section("① ScalarLevel —— 上限是数据，不是常量（只读，永远越不过）")
# ======================================================================

lv = L.ScalarLevel("音量", 30, limit=100, min_value=0)
print(f"    构造：{lv!r}")
check("[①] 初值正确", lv.value == 30, f"实际 {lv.value}")
check("[①] limit 可读", lv.limit == 100, f"实际 {lv.limit}")
check("[①] min_value 可读", lv.min_value == 0, f"实际 {lv.min_value}")

# --- limit 必须只读
check("[①] limit 写入抛 AttributeError", is_readonly(lv, "limit"))
check("[①] limit 写失败后仍是 100", lv.limit == 100, f"实际 {lv.limit}")
print(f"    limit 只读验证：{lv.limit}（赋值后没变）")

# --- apply 三种操作
ok1, msg1 = lv.apply("increase", 10)
print(f"    30 +10 → {lv.value}   {msg1!r}")
check("[①] increase 生效", lv.value == 40 and ok1, f"实际 {lv.value} {ok1}")
check("[①] increase 消息含新值", "40" in msg1, msg1)

ok2, msg2 = lv.apply("decrease", 15)
print(f"    40 -15 → {lv.value}   {msg2!r}")
check("[①] decrease 生效", lv.value == 25 and ok2, f"实际 {lv.value} {ok2}")

ok3, msg3 = lv.apply("set", 70)
print(f"    set 70  → {lv.value}   {msg3!r}")
check("[①] set 生效", lv.value == 70 and ok3, f"实际 {lv.value} {ok3}")

# --- 上限截断：最重要的断言
ok4, msg4 = lv.apply("increase", 999)
print(f"    70 +999 → {lv.value}   {msg4!r}")
check("[①] increase 越上限被截断到 100", lv.value == 100, f"实际 {lv.value}")
check("[①] 越限时 apply 返回 False", ok4 is False, f"实际 {ok4}")
check("[①] 越限消息说明已截断", "截断" in msg4, msg4)

ok5, msg5 = lv.apply("set", 100000)
print(f"    set 100000 → {lv.value}   {msg5!r}")
check("[①] set 超上限被截断到 100", lv.value == 100, f"实际 {lv.value}")

# --- 下限截断
ok6, msg6 = lv.apply("decrease", 500)
print(f"    100 -500 → {lv.value}   {msg6!r}")
check("[①] decrease 越下限被截断到 0", lv.value == 0, f"实际 {lv.value}")
check("[①] 越下限时 apply 返回 False", ok6 is False, f"实际 {ok6}")

# --- 连续打 200 次 increase 也越不过上限
lv.value = 0
for _ in range(200):
    lv.apply("increase", 10)
print(f"    连续 increase×200 后 → {lv.value}")
check("[①] 连续 200 次 increase 仍不超过 limit", lv.value == 100, f"实际 {lv.value}")

# --- 非法操作
ok7, msg7 = lv.apply("multiply", 2)
print(f"    非法 op → ok={ok7} msg={msg7!r}")
check("[①] 未知 op 返回 False", ok7 is False)
check("[①] 未知 op 不改 value", lv.value == 100, f"实际 {lv.value}")

# --- can() 只试算不改状态
lv.value = 80
preview = lv.can("increase", 50)
print(f"    can(+50) 预览 = {preview}，value 仍是 {lv.value}")
check("[①] can() 预览被截断", preview == 100, f"实际 {preview}")
check("[①] can() 不改变状态", lv.value == 80, f"实际 {lv.value}")

# --- 构造时 limit < min_value 要报错
try:
    L.ScalarLevel("坏", 0, limit=-5)
    check("[①] limit<min_value 构造应报错", False)
except ValueError:
    check("[①] limit<min_value 构造报 ValueError", True)

# --- 不给 amount 时的默认步长
lv2 = L.ScalarLevel("亮度", 50, limit=100)
lv2.apply("increase")
print(f"    默认步长 increase：50 → {lv2.value}")
check("[①] increase 缺省 amount 也有步长", lv2.value > 50, f"实际 {lv2.value}")

# --- 全局音量控制器
v0, lim0 = L._get_volume_state()
print(f"    全局音量控制器：value={v0}, limit={lim0}")
check("[①] 全局音量 limit 为 100", lim0 == 100, f"实际 {lim0}")
check("[①] 全局音量 limit 只读", is_readonly(L._volume_state, "limit"))


# ======================================================================
section("② 三分法 —— act_set_volume(op=...)，旧单参数调用行为不变")
# ======================================================================

# --- 旧调用：act_set_volume(50) 单参数，dry
old_ok, old_msg = L.act_set_volume(50, True)
print(f"    act_set_volume(50, True) → {old_ok} {old_msg!r}")
check("[②] 旧调用返回 True", old_ok is True, f"实际 {old_ok}")
check("[②] 旧调用消息格式不变（音量设为 50）",
      old_msg == "[dry] 音量设为 50", f"实际 {old_msg!r}")

# --- 旧调用：只给一个参数（dry 用默认 False 会真调硬件，这里验证签名兼容即可）
import inspect  # noqa: E402
sig = inspect.signature(L.act_set_volume)
params = list(sig.parameters)
print(f"    act_set_volume 签名：{sig}")
check("[②] 第一个参数是 value", params[0] == "value", f"实际 {params}")
check("[②] dry 仍是第二个参数（位置兼容）", params[1] == "dry", f"实际 {params}")
check("[②] op 是新加的第三个参数且有默认值",
      params[2] == "op" and sig.parameters["op"].default == "set",
      f"实际 {params} / {sig.parameters.get('op')}")
check("[②] 旧写法 act_set_volume(50, dry=True) 可用",
      L.act_set_volume(50, dry=True)[1] == "[dry] 音量设为 50")

# --- 三种 op 的 dry 行为
fixed_ok, fixed_msg = L.act_set_volume(30, True, op="set")
print(f"    op=set 30      → {fixed_msg!r}")
check("[②] op=set 生效并同步逻辑状态", L._volume_state.value == 30,
      f"实际 {L._volume_state.value}")

inc_ok, inc_msg = L.act_set_volume(10, True, op="increase")
print(f"    op=increase 10 → {inc_msg!r}")
check("[②] op=increase 逻辑值 +10（30→40）", L._volume_state.value == 40,
      f"实际 {L._volume_state.value}")
check("[②] op=increase 返回 True", inc_ok is True)

dec_ok, dec_msg = L.act_set_volume(25, True, op="decrease")
print(f"    op=decrease 25 → {dec_msg!r}")
check("[②] op=decrease 逻辑值 -25（40→15）", L._volume_state.value == 15,
      f"实际 {L._volume_state.value}")

# --- 相对量也要被上限截断
L._volume_state.value = 95
cap_ok, cap_msg = L.act_set_volume(50, True, op="increase")
print(f"    95 +50（上限 100）→ {L._volume_state.value}  {cap_msg!r}")
check("[②] increase 被上限截断到 100", L._volume_state.value == 100,
      f"实际 {L._volume_state.value}")

L._volume_state.value = 5
floor_msg = L.act_set_volume(50, True, op="decrease")[1]
print(f"    5 -50（下限 0）→ {L._volume_state.value}  {floor_msg!r}")
check("[②] decrease 被下限截断到 0", L._volume_state.value == 0,
      f"实际 {L._volume_state.value}")

# --- 相对量的 op 别名
L._volume_state.value = 40
L.act_set_volume(5, True, op="up")
check("[②] op 别名 up 等价 increase", L._volume_state.value == 45,
      f"实际 {L._volume_state.value}")
L.act_set_volume(5, True, op="down")
check("[②] op 别名 down 等价 decrease", L._volume_state.value == 40,
      f"实际 {L._volume_state.value}")

# --- 大小写 / 空格容错
L._volume_state.value = 40
L.act_set_volume(10, True, op="  INCREASE ")
check("[②] op 大小写与空格容错", L._volume_state.value == 50,
      f"实际 {L._volume_state.value}")

# --- 剧本里的调音量（dry 走完整 set_volume 动作）
L._volume_state.value = L.SAFE_VOLUME
for name, params, want_ok in [
    ("音量调大", {}, True),
    ("音量调小", {}, True),
    ("调音量", {"level": "50"}, True),
]:
    book = BOOKS[name]
    r, out = quiet(L.run_playbook, name, book, params, APPS, dry=True,
                   emit=None)
    ok_, msg_ = r
    print(f"    剧本「{name}」→ ok={ok_} {msg_!r}")
    check(f"[②] 剧本「{name}」执行成功", ok_ is want_ok, f"实际 {ok_} {msg_}")

# 调音量的 {level} 真的生效
L._volume_state.value = 10
L.run_playbook("调音量", BOOKS["调音量"], {"level": "80"}, APPS, dry=True,
               emit=lambda *_: None)
print(f"    「音量调到80」后逻辑音量 = {L._volume_state.value}")
check("[②] 剧本「调音量」把 level 参数落到音量上",
      L._volume_state.value == 80, f"实际 {L._volume_state.value}")

# 调音量超上限
L.run_playbook("调音量", BOOKS["调音量"], {"level": "999"}, APPS, dry=True,
               emit=lambda *_: None)
print(f"    「音量调到999」后逻辑音量 = {L._volume_state.value}")
check("[②] 剧本调音量超上限被截断", L._volume_state.value == 100,
      f"实际 {L._volume_state.value}")

# --- 老的 set_volume 剧本写法仍然工作（不带 op）
old_pb = {"steps": [{"action": "set_volume", "value": 33, "label": "老写法"}]}
L._volume_state.value = 0
ok_old, msg_old = L.run_playbook("老写法", old_pb, {}, APPS, dry=True,
                                 emit=lambda *_: None)
print(f"    老式 set_volume{{value:33}} → ok={ok_old} 逻辑音量={L._volume_state.value}")
check("[②] 老式 set_volume 剧本仍可用",
      ok_old is True and L._volume_state.value == 33,
      f"实际 {ok_old} {L._volume_state.value}")


# ======================================================================
section("③ 双层急停 —— 取消标志 + 状态归零，run_playbook 每步前检查")
# ======================================================================

# --- 第一层：标志命中后 run_playbook 立刻中止
L._volume_state.value = 60
L._ABORT["flag"] = True
long_book = {"steps": [
    {"action": "notify", "text": "第1步"},
    {"action": "notify", "text": "第2步"},
    {"action": "notify", "text": "第3步"},
]}
lines = []
ok_ab, msg_ab = L.run_playbook("长剧本", long_book, {}, APPS, dry=True,
                               emit=lines.append)
print(f"    标志=True 跑 3 步剧本 → ok={ok_ab} {msg_ab!r}")
for line in lines:
    print(f"       | {line}")
check("[③] 标志命中时剧本返回失败", ok_ab is False, f"实际 {ok_ab}")
check("[③] 消息说明被急停取消", "急停" in msg_ab, msg_ab)
check("[③] 一步都没执行（没有任何 [1/3] 行）",
      not any("[1/3]" in l for l in lines), f"实际 {lines}")
check("[③] emit 里有中止提示", any("急停" in l for l in lines), f"实际 {lines}")

# --- 标志复位后能正常跑
L._ABORT["flag"] = False
ok_norm, msg_norm = L.run_playbook("长剧本", long_book, {}, APPS, dry=True,
                                   emit=lambda *_: None)
print(f"    标志=False 同一剧本 → ok={ok_norm} {msg_norm!r}")
check("[③] 标志复位后剧本正常执行", ok_norm is True, f"实际 {ok_norm}")

# --- 第二层：emergency_stop 把音量归零
L._volume_state.value = 90
L._ABORT["flag"] = False
stop_lines = []
st_ok, st_msg = L.emergency_stop(emit=stop_lines.append, dry=True)
print(f"    emergency_stop(dry=True) → {st_ok} {st_msg!r}")
for line in stop_lines:
    print(f"       | {line}")
check("[③] emergency_stop 返回成功", st_ok is True, f"实际 {st_ok}")
check("[③] 音量归零到 SAFE_VOLUME(50)", L._volume_state.value == L.SAFE_VOLUME,
      f"实际 {L._volume_state.value}")
check("[③] 急停输出两层提示",
      sum(1 for l in stop_lines if "急停" in l) == 2, f"实际 {stop_lines}")
check("[③] 急停后标志自动复位（下一条命令能跑）",
      L._ABORT["flag"] is False, f"实际 {L._ABORT}")
check("[③] 归零后音量不超过上限", L._volume_state.value <= L._volume_state.limit)

# --- 急停之后紧接着跑剧本，必须能正常执行（不是永久停机）
ok_after, _msg_after = L.run_playbook("长剧本", long_book, {}, APPS, dry=True,
                                      emit=lambda *_: None)
check("[③] 急停后剧本仍能正常执行", ok_after is True, f"实际 {ok_after}")

# --- 急停剧本「停止 / 取消 / 算了」都能触发
for word in ("停止", "取消", "算了"):
    L._volume_state.value = 88
    name, params, how = L.match_playbook(word, BOOKS)
    print(f"    「{word}」→ 剧本 {name}（{how}）")
    check(f"[③] 「{word}」命中急停剧本", name == "急停", f"实际 {name!r}")
    if name:
        ok_s, msg_s = L.run_playbook(name, BOOKS[name], params, APPS,
                                     dry=True, emit=lambda *_: None)
        check(f"[③] 说「{word}」后音量被归零",
              ok_s is True and L._volume_state.value == L.SAFE_VOLUME,
              f"实际 {ok_s} {L._volume_state.value}")

# --- 完整 route：说「停止」走 Tier 1.5 → 急停
L._volume_state.value = 95
res_stop = L.route("停止", APPS, BOOKS, dry=True, use_ai=False)
print(f"    route('停止') → {res_stop!s}")
check("[③] route('停止') 命中 Tier 1.5 剧本「急停」",
      res_stop.ok is True and res_stop.tier == 1.5 and res_stop.matched == "急停",
      f"实际 tier={res_stop.tier} matched={res_stop.matched}")
check("[③] 通过 route 说「停止」音量归零",
      L._volume_state.value == L.SAFE_VOLUME, f"实际 {L._volume_state.value}")

# --- 急停的取消标志优先于在途命令（同一剧本里前面步骤已经做了事，后面必须停）
L._ABORT["flag"] = True
L._volume_state.value = 70
ok_p, msg_p = L.run_playbook("调音量", BOOKS["调音量"], {"level": "20"},
                             APPS, dry=True, emit=lambda *_: None)
print(f"    带标志跑「调音量」→ ok={ok_p} 音量={L._volume_state.value} {msg_p!r}")
check("[③] 急停标志优先于在途命令（音量没被改）",
      ok_p is False and L._volume_state.value == 70,
      f"实际 {ok_p} {L._volume_state.value}")
L._ABORT["flag"] = False


# ======================================================================
section("④ 心跳 —— touch / is_alive / 断连即失效，route 成功时 touch")
# ======================================================================

hb = L.Heartbeat(max_idle=10)
print(f"    新建：{hb!r}")
check("[④] 新建时 last_ok 为 None", hb.last_ok is None, f"实际 {hb.last_ok}")
check("[④] 从没成功过 → is_alive()=False", hb.is_alive() is False)
check("[④] 从没成功过 → idle() 为 None", hb.idle() is None)

hb.touch()
print(f"    touch 后：{hb.describe()}")
check("[④] touch 后 last_ok 有值", hb.last_ok is not None)
check("[④] touch 后 is_alive()=True", hb.is_alive() is True)
check("[④] touch 计数 +1", hb.count == 1, f"实际 {hb.count}")
check("[④] idle 很小（刚 touch）", hb.idle() < 1.0, f"实际 {hb.idle()}")

# --- 超时即失联（把时间戳往回拨，不真的 sleep）
hb.last_ok -= 11
print(f"    把 last_ok 往回拨 11s：{hb.describe()}")
check("[④] 超过 max_idle → is_alive()=False", hb.is_alive() is False)
check("[④] is_alive(max_idle=60) 仍在线", hb.is_alive(60) is True)
check("[④] 失联时 describe 含「失联」", "失联" in hb.describe(), hb.describe())

# --- touch 重新上线
hb.touch()
check("[④] touch 后重新在线", hb.is_alive() is True)
check("[④] 累计计数为 2", hb.count == 2, f"实际 {hb.count}")

# --- 全局心跳：route 成功时 touch
L.HEARTBEAT.last_ok = None
L.HEARTBEAT.count = 0
before_count = L.HEARTBEAT.count
res_ok = L.route("打开记事本", APPS, BOOKS, dry=True, use_ai=False,
                 emit=lambda *_: None)
print(f"    route('打开记事本') ok={res_ok.ok} 心跳={L.HEARTBEAT.describe()}")
check("[④] route 成功后心跳计数 +1", L.HEARTBEAT.count == before_count + 1,
      f"实际 {L.HEARTBEAT.count}")
check("[④] route 成功后 is_alive()=True", L.HEARTBEAT.is_alive() is True)

# --- route 失败时不应 touch
count_before_fail = L.HEARTBEAT.count
res_bad = L.route("今天天气不错适合出去走走", APPS, BOOKS, dry=True,
                  use_ai=False, emit=lambda *_: None)
print(f"    route(不匹配) ok={res_bad.ok} 心跳计数 {count_before_fail}→{L.HEARTBEAT.count}")
check("[④] route 失败不 touch", L.HEARTBEAT.count == count_before_fail,
      f"实际 {L.HEARTBEAT.count}")

# --- 失败后把时间拨回去，is_alive 应该变 False
L.HEARTBEAT.last_ok -= 100000
check("[④] 长时间没成功执行 → 全局心跳失联", L.HEARTBEAT.is_alive() is False,
      L.HEARTBEAT.describe())
check("[④] describe 显示失联", "失联" in L.HEARTBEAT.describe(),
      L.HEARTBEAT.describe())

# --- 恢复
L.route("打开记事本", APPS, BOOKS, dry=True, use_ai=False,
        emit=lambda *_: None)
check("[④] 再次成功执行后恢复在线", L.HEARTBEAT.is_alive() is True)


# ======================================================================
section("⑤ 收尾 —— 模块级对象、--check 用到的接口都在")
# ======================================================================

check("[⑤] _ABORT 是模块级 dict 且含 flag 键",
      isinstance(getattr(L, "_ABORT", None), dict) and "flag" in L._ABORT)
check("[⑤] SAFE_VOLUME 已定义且在上限内",
      0 <= L.SAFE_VOLUME <= 100, f"实际 {L.SAFE_VOLUME}")
check("[⑤] HEARTBEAT 是 Heartbeat 实例", isinstance(L.HEARTBEAT, L.Heartbeat))
check("[⑤] _get_volume_state 返回 (value, limit)",
      L._get_volume_state() == (L._volume_state.value, 100),
      f"实际 {L._get_volume_state()}")
check("[⑤] 剧本「调音量」/「音量调大」/「音量调小」/「急停」都在",
      all(n in BOOKS for n in ("调音量", "音量调大", "音量调小", "急停")),
      f"实际 {list(BOOKS)}")

# --check 里那两行不能因为缺东西而崩
check("[⑤] Heartbeat.describe() 可用于 --check", isinstance(
    L.HEARTBEAT.describe(), str))
print(f"    --check 会打印：助手在线  {L.HEARTBEAT.describe()}")
print(f"    --check 会打印：音量上限  {L._volume_state.value}/{L._volume_state.limit}")

# --- 模块可重新导入（没有循环依赖 / 语法外的副作用）
try:
    importlib.reload(importlib.import_module("launcher"))
    check("[⑤] launcher 可重新导入", True)
except Exception as e:  # pragma: no cover
    check("[⑤] launcher 可重新导入", False, repr(e))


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
