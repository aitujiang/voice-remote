# -*- coding: utf-8 -*-
"""voicecore.result 的验收测试。

覆盖：
  · success / fail 构造
  · __bool__ / unwrap / map
  · from_tuple / from_bool / from_optional 各种输入
  · frozen 不可变
  · 错误码常量完整
  · 与 launcher.RouteResult 互相转换（to_route_result / from_route_result）

不修改任何现有文件；launcher 只在「互转」那一节以只读方式 import。
运行：.venv\\Scripts\\python.exe _test_result.py
"""

import sys
from dataclasses import FrozenInstanceError

from voicecore.result import (
    Result, ResultError, ErrorCode, E, ERROR_CODES, is_error_code,
    from_tuple, from_bool, from_optional,
    from_route_result, to_route_result,
)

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


def raises(exc_type, fn, *a, **kw):
    """调用 fn，期望抛 exc_type，返回异常对象；没抛返回 None。"""
    try:
        fn(*a, **kw)
    except exc_type as e:
        return e
    except Exception:
        return None
    return None


# ======================================================================
section("① success / fail 构造")
# ======================================================================

r = Result.success()
print(f"    Result.success() = {r!r}")
check("[①] success 不传参 ok=True", r.ok is True)
check("[①] success 不传参 value 为 None", r.value is None)
check("[①] success 不传参 error/code 为空", r.error == "" and r.code == "")

r = Result.success(42)
check("[①] success 带 value", r.value == 42 and r.ok is True)

r = Result.success("记事本", tier=1, matched="记事本")
print(f"    Result.success('记事本', tier=1, matched='记事本') -> {r!r}")
check("[①] success 的 **detail 进 detail", r.detail == {"tier": 1, "matched": "记事本"},
      f"实际 {r.detail}")
check("[①] success 的 value 独立于 detail", r.value == "记事本", f"实际 {r.value}")

# --- fail：只给错误码
r = Result.fail(E.APP_NOT_FOUND)
print(f"    Result.fail(E.APP_NOT_FOUND) = {r!r}")
check("[①] fail(码) ok=False", r.ok is False)
check("[①] fail(码) code 被填上", r.code == E.APP_NOT_FOUND, f"实际 {r.code!r}")
check("[①] fail(码) error 也非空（不会报错却没说啥）", r.error != "", f"实际 {r.error!r}")

# --- fail：消息 + 码 + detail
r = Result.fail("找不到应用「记事本」", E.APP_NOT_FOUND, app="记事本")
print(f"    Result.fail(消息, 码, app=...) = {r!r}")
check("[①] fail 的 error 是原消息", r.error == "找不到应用「记事本」")
check("[①] fail 的 code 是错误码", r.code == E.APP_NOT_FOUND)
check("[①] fail 的 detail 保留关键字", r.detail == {"app": "记事本"}, f"实际 {r.detail}")
check("[①] fail 的 value 为 None", r.value is None)

# --- fail：什么都不给也不能崩
r = Result.fail()
check("[①] fail() 不传参 ok=False 且不抛异常", r.ok is False)

# --- detail 默认不共享（重要：default_factory）
a, b = Result.success(), Result.success()
a.detail["x"] = 1
check("[①] detail 默认值不是共享的同一个 dict", "x" not in b.detail,
      f"实际 {b.detail}")


# ======================================================================
section("② __bool__ / unwrap / map")
# ======================================================================

check("[②] bool(成功) 为 True", bool(Result.success(0)) is True)
check("[②] bool(失败) 为 False", bool(Result.fail("x")) is False)
print("    if Result.success(): -> 进入分支")
if Result.success():
    check("[②] if 成功结果直接进分支", True)
else:
    check("[②] if 成功结果直接进分支", False)
if Result.fail("x"):
    check("[②] if 失败结果不进分支", False)
else:
    check("[②] if 失败结果不进分支", True)

# --- unwrap 成功
check("[②] unwrap() 成功返回 value", Result.success(7).unwrap() == 7)
check("[②] unwrap() 成功返回 None 也不抛", Result.success().unwrap() is None)

# --- unwrap 失败抛 ResultError
e = raises(ResultError, Result.fail("炸了", E.INTERNAL).unwrap)
print(f"    unwrap 失败抛出：{e!r}")
check("[②] unwrap() 失败抛 ResultError", e is not None)
check("[②] ResultError 带 code", e is not None and e.code == E.INTERNAL,
      f"实际 {getattr(e, 'code', None)!r}")
check("[②] ResultError 的 str 含消息", e is not None and "炸了" in str(e), str(e))
check("[②] ResultError 是 Exception 子类", isinstance(e, Exception))

# --- unwrap_or
check("[②] unwrap_or 成功取 value", Result.success(3).unwrap_or(99) == 3)
check("[②] unwrap_or 失败取默认", Result.fail("x").unwrap_or(99) == 99)

# --- map
m = Result.success(10).map(lambda v: v * 2)
print(f"    Result.success(10).map(x*2) = {m!r}")
check("[②] map 成功时变换 value", m.ok is True and m.value == 20, f"实际 {m}")
check("[②] map 保留 detail",
      Result.success(1, a=2).map(str).detail == {"a": 2})

called = {"n": 0}


def boom(v):
    called["n"] += 1
    raise AssertionError("失败结果不应该调用 map 的函数")


mf = Result.fail("坏", E.INTERNAL)
mf2 = mf.map(boom)
print(f"    Result.fail.map(...) = {mf2!r}")
check("[②] map 失败时不调用 fn", called["n"] == 0, f"实际调用 {called['n']} 次")
check("[②] map 失败时原样返回（同一对象）", mf2 is mf)
check("[②] map 失败时保留 code", mf2.code == E.INTERNAL)

# --- map_error
me = Result.fail("旧消息", E.APP_NOT_FOUND).map_error(lambda s: s + "！")
check("[②] map_error 改 error", me.error == "旧消息！", f"实际 {me.error!r}")
check("[②] map_error 保留 code", me.code == E.APP_NOT_FOUND)
check("[②] map_error 对成功结果不动", Result.success(1).map_error(boom) is not None)

# --- 解包兼容 (bool, value)
ok_, val_ = Result.success("音量已设为 40")
print(f"    ok, value = Result.success(...) -> {ok_}, {val_!r}")
check("[②] 可解包成 (ok, value)", ok_ is True and val_ == "音量已设为 40")


# ======================================================================
section("③ from_tuple / from_bool / from_optional")
# ======================================================================

# --- from_tuple：成功
r = from_tuple((True, "音量已设为 40"))
print(f"    from_tuple((True, '音量已设为 40')) = {r!r}")
check("[③] from_tuple 成功 ok=True", r.ok is True)
check("[③] from_tuple 成功 error 为空", r.error == "")
check("[③] from_tuple 成功 value=消息", r.value == "音量已设为 40", f"实际 {r.value!r}")
check("[③] from_tuple 成功保留 message 到 detail", r.detail.get("message") == "音量已设为 40")

# --- from_tuple：失败
r = from_tuple((False, "调音量失败：xxx"))
print(f"    from_tuple((False, '调音量失败：xxx')) = {r!r}")
check("[③] from_tuple 失败 ok=False", r.ok is False)
check("[③] from_tuple 失败 error=消息", r.error == "调音量失败：xxx", f"实际 {r.error!r}")
check("[③] from_tuple 失败 value 为 None", r.value is None)

# --- from_tuple：项目里真实存在的各种形状
for label, t, want_ok in [
    ("(True, '已激活 X')", (True, "已激活 「记事本」"), True),
    ("(False, '「X」启动失败')", (False, "「记事本」启动失败（试过 a, b）"), False),
    ("(True, '') 空消息成功", (True, ""), True),
    ("[True, 'list 形式']", [True, "list 形式"], True),
]:
    r = from_tuple(t)
    print(f"    {label:28} -> ok={r.ok} error={r.error!r} value={r.value!r}")
    check(f"[③] from_tuple 处理 {label}", r.ok is want_ok, f"实际 {r.ok}")

# --- from_tuple：三元（顺手支持）
r = from_tuple((True, "ok", {"extra": 1}))
check("[③] from_tuple 支持三元组", r.ok is True and r.value == "ok")
check("[③] from_tuple 三元组的第三项进 detail",
      r.detail.get("extra") == [{"extra": 1}], f"实际 {r.detail}")

# --- from_tuple：幂等（传 Result 原样返回）
orig = Result.success(1)
check("[③] from_tuple(Result) 原样返回", from_tuple(orig) is orig)

# --- from_tuple：非法输入
e = raises(TypeError, from_tuple, "不是元组")
check("[③] from_tuple 非元组抛 TypeError", e is not None)
check("[③] from_tuple(()) 不崩且判失败",
      from_tuple(()).ok is False and from_tuple(()).code == E.INTERNAL)

# --- from_bool
r = from_bool(True, "成功了", "失败了")
print(f"    from_bool(True, '成功了', '失败了') = {r!r}")
check("[③] from_bool(True) ok=True", r.ok is True)
check("[③] from_bool(True) value=msg_ok", r.value == "成功了", f"实际 {r.value!r}")
r = from_bool(False, "成功了", "启动失败")
print(f"    from_bool(False, '成功了', '启动失败') = {r!r}")
check("[③] from_bool(False) ok=False", r.ok is False)
check("[③] from_bool(False) error=msg_err", r.error == "启动失败", f"实际 {r.error!r}")
check("[③] from_bool 幂等", from_bool(orig) is orig)
check("[③] from_bool(None) 判失败（None 是假值）", from_bool(None).ok is False)
check("[③] from_bool(0) 判失败", from_bool(0).ok is False)
check("[③] from_bool(False) 无 msg 时有兜底文案", from_bool(False).error != "")

# --- from_optional：对应 transcribe() -> str | None
r = from_optional("打开记事本", err="没听清")
print(f"    from_optional('打开记事本') = {r!r}")
check("[③] from_optional 非 None ok=True", r.ok is True and r.value == "打开记事本")
r = from_optional(None, E.ASR_EMPTY)
print(f"    from_optional(None, E.ASR_EMPTY) = {r!r}")
check("[③] from_optional(None) ok=False", r.ok is False)
check("[③] from_optional(None) 用错误码填 code", r.code == E.ASR_EMPTY, f"实际 {r.code!r}")
check("[③] from_optional(None) 用错误码填 error", r.error == E.ASR_EMPTY)

r = from_optional(None, "识别为空", E.ASR_EMPTY)
check("[③] from_optional(None, 消息, 码)",
      r.ok is False and r.error == "识别为空" and r.code == E.ASR_EMPTY)

# --- from_optional：0 / "" / False 是有效值，不算失败
for v in (0, "", False, [], {}):
    r = from_optional(v)
    check(f"[③] from_optional({v!r}) 视为成功", r.ok is True, f"实际 {r.ok}")
check("[③] from_optional 幂等", from_optional(orig) is orig)


# ======================================================================
section("④ frozen 不可变")
# ======================================================================

r = Result.success(1, a=2)
print(f"    尝试修改：{r!r}")
e = raises(FrozenInstanceError, setattr, r, "ok", False)
print(f"    r.ok = False -> {type(e).__name__ if e else '没报错'}")
check("[④] 改 ok 抛 FrozenInstanceError", e is not None)
check("[④] 改 ok 后值仍是 True", r.ok is True)
check("[④] 改 value 抛 FrozenInstanceError",
      raises(FrozenInstanceError, setattr, r, "value", 999) is not None)
check("[④] 改 code 抛 FrozenInstanceError",
      raises(FrozenInstanceError, setattr, r, "code", "X") is not None)
check("[④] 改 error 抛 FrozenInstanceError",
      raises(FrozenInstanceError, setattr, r, "error", "X") is not None)

# dataclasses.replace 能造出一个新的（这是推荐的「改」法）
from dataclasses import replace  # noqa: E402
r2 = replace(r, value=100)
print(f"    replace(r, value=100) -> {r2!r}（原对象 {r!r}）")
check("[④] replace 造新对象且原对象不变",
      r2.value == 100 and r.value == 1)
check("[④] replace 出的也是 frozen",
      raises(FrozenInstanceError, setattr, r2, "ok", False) is not None)

# 相等比较（dataclass 自动生成 __eq__）
check("[④] 相同字段的两个 Result 相等",
      Result.success(1, a=2) == Result.success(1, a=2))
check("[④] 不同 Result 不相等", Result.success(1) != Result.fail("x"))
try:
    _h = hash(Result.fail("x", E.INTERNAL))
    _hashable = isinstance(_h, int)
except TypeError:  # pragma: no cover
    _hashable = False
check("[④] Result 可哈希（frozen 才有这个能力，能放进 set/dict 键）", _hashable)

# --- as_dict
d = Result.fail("坏了", E.INTERNAL, app="x").as_dict()
print(f"    as_dict() = {d}")
for k in ("ok", "value", "error", "code", "detail"):
    check(f"[④] as_dict 含字段 {k}", k in d, f"实际键 {list(d)}")


# ======================================================================
section("⑤ 错误码常量完整")
# ======================================================================

REQUIRED = [
    "APP_NOT_FOUND", "APP_LAUNCH_FAILED", "UIA_NOT_FOUND", "UIA_TIMEOUT",
    "AUDIO_NO_DEVICE", "AUDIO_SILENT", "ASR_HALLUCINATION", "ASR_EMPTY",
    "SEARCH_NO_SITE", "SEARCH_NO_QUERY", "CAP_NO_EXECUTOR", "CAP_NEED_CONFIRM",
    "ABORTED", "INTERNAL",
]
print(f"    错误码表（{len(ERROR_CODES)} 个）：")
for name in REQUIRED:
    present = hasattr(ErrorCode, name)
    val = getattr(ErrorCode, name, None)
    print(f"      {name:20} {'= ' + val if present else '缺失'}")
    check(f"[⑤] 错误码 {name} 存在", present)
    check(f"[⑤] 错误码 {name} 的值等于名字", val == name, f"实际 {val!r}")

check("[⑤] ERROR_CODES 数量 == 14", len(ERROR_CODES) == 14, f"实际 {len(ERROR_CODES)}")
check("[⑤] 要求的 14 个码都在 ERROR_CODES 里",
      set(REQUIRED) <= ERROR_CODES, f"缺 {set(REQUIRED) - ERROR_CODES}")
check("[⑤] ERROR_CODES 无重复", len(set(ERROR_CODES)) == len(ERROR_CODES))
check("[⑤] 所有码都是大写", all(c == c.upper() for c in ERROR_CODES),
      f"非大写 {[c for c in ERROR_CODES if c != c.upper()]}")
check("[⑤] ERROR_CODES 是 frozenset（不可被误改）",
      isinstance(ERROR_CODES, frozenset), f"实际 {type(ERROR_CODES)}")
check("[⑤] E 是 ErrorCode 的别名", E is ErrorCode)

# --- is_error_code
check("[⑤] is_error_code(合法码) True", is_error_code(E.APP_NOT_FOUND))
check("[⑤] is_error_code('瞎写的') False", is_error_code("瞎写的") is False)
check("[⑤] is_error_code(None) False", is_error_code(None) is False)
check("[⑤] is_error_code(123) False", is_error_code(123) is False)

# --- Result.fail 自动区分「码」和「消息」
_r_code_only = Result.fail(E.UIA_TIMEOUT)
check("[⑤] fail 只给码时 code 与 error 都对上",
      _r_code_only.code == E.UIA_TIMEOUT and _r_code_only.error == E.UIA_TIMEOUT,
      f"实际 code={_r_code_only.code!r} error={_r_code_only.error!r}")
r = Result.fail("自定义消息", E.ABORTED)
check("[⑤] fail 给中文消息时不把它当码",
      r.code == E.ABORTED and r.error == "自定义消息")


# ======================================================================
section("⑥ 与 launcher.RouteResult 互相转换")
# ======================================================================

try:
    import launcher as L
    HAS_L = True
    print(f"    launcher 已导入，RouteResult = {L.RouteResult}")
except Exception as ex:  # pragma: no cover
    HAS_L = False
    print(f"    !! 导入 launcher 失败：{ex!r}")

if HAS_L:
    RR = L.RouteResult

    # --- 成功转换
    rr_ok = RR(ok=True, tier=1, matched="记事本", reason="精确匹配「记事本」",
               message="[dry] 启动 记事本", elapsed=0.01, text="打开记事本", dry=True)
    res = from_route_result(rr_ok)
    print(f"    from_route_result(成功) = {res!r}")
    check("[⑥] RouteResult 成功 -> Result.ok", res.ok is True)
    check("[⑥] RouteResult 成功 -> value=matched", res.value == "记事本", f"实际 {res.value!r}")
    check("[⑥] RouteResult 成功 -> detail 保留 tier",
          res.detail.get("tier") == 1, f"实际 {res.detail.get('tier')!r}")
    check("[⑥] RouteResult 成功 -> detail 保留 dry",
          res.detail.get("dry") is True)

    # --- 失败转换
    rr_bad = RR(ok=False, tier=None, matched=None, reason="没有匹配到任何任务",
                message="没有匹配到任何任务", elapsed=0.02, text="随便说", dry=True)
    res = from_route_result(rr_bad)
    print(f"    from_route_result(失败) = {res!r}")
    check("[⑥] RouteResult 失败 -> Result 为假", bool(res) is False)
    check("[⑥] RouteResult 失败 -> error 用 reason",
          res.error == "没有匹配到任何任务", f"实际 {res.error!r}")

    # --- None 保护
    check("[⑥] from_route_result(None) 判失败",
          from_route_result(None).ok is False)
    check("[⑥] from_route_result(Result) 幂等",
          from_route_result(orig) is orig)

    # --- 反向：Result -> RouteResult
    back = to_route_result(Result.success("记事本", tier=1, matched="记事本",
                                          reason="精确匹配「记事本」",
                                          message="已启动", elapsed=0.5,
                                          text="打开记事本", dry=False),
                           cls=RR)
    print(f"    to_route_result(成功) = {back!s}")
    check("[⑥] Result -> RouteResult 类型正确", isinstance(back, RR))
    check("[⑥] Result -> RouteResult ok 保持", back.ok is True)
    check("[⑥] Result -> RouteResult tier 保持", back.tier == 1, f"实际 {back.tier!r}")
    check("[⑥] Result -> RouteResult matched 保持", back.matched == "记事本")
    check("[⑥] Result -> RouteResult text 保持", back.text == "打开记事本")

    # --- 反向：失败
    backf = to_route_result(Result.fail("启动失败", E.APP_LAUNCH_FAILED), cls=RR)
    print(f"    to_route_result(失败) = {backf!s}")
    check("[⑥] Result 失败 -> RouteResult.ok False", backf.ok is False)
    check("[⑥] Result 失败 -> RouteResult.reason 是错误消息",
          backf.reason == "启动失败", f"实际 {backf.reason!r}")

    # --- 往返：RouteResult -> Result -> RouteResult 关键字段不丢
    rt = to_route_result(from_route_result(rr_ok), cls=RR)
    check("[⑥] 往返后 ok 一致", rt.ok == rr_ok.ok)
    check("[⑥] 往返后 tier 一致", rt.tier == rr_ok.tier)
    check("[⑥] 往返后 matched 一致", rt.matched == rr_ok.matched)
    check("[⑥] 往返后 reason 一致", rt.reason == rr_ok.reason)
    check("[⑥] 往返后 message 一致", rt.message == rr_ok.message)
    check("[⑥] 往返后 text 一致", rt.text == rr_ok.text)

    # --- 真实 route() 产物能转
    try:
        real = L.route("打开记事本", L.load_apps(), L.load_playbooks(),
                       dry=True, use_ai=False)
        real_res = from_route_result(real)
        print(f"    真实 route() 转换 -> {real_res!r}")
        check("[⑥] 真实 route() 结果可转 Result", real_res.ok is True)
        check("[⑥] 真实 route() 转换后 value 是 matched",
              real_res.value == real.matched, f"实际 {real_res.value!r} vs {real.matched!r}")
    except Exception as ex:  # pragma: no cover
        print(f"    !! 真实 route() 跳过：{ex!r}")

    # --- to_route_result 不传 cls 时延迟 import
    back_auto = to_route_result(Result.success("x"))
    check("[⑥] to_route_result 不传 cls 时自动取 launcher.RouteResult",
          isinstance(back_auto, RR))
else:  # pragma: no cover
    check("[⑥] launcher 可导入", False, "无法导入 launcher")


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
