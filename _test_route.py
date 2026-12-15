# -*- coding: utf-8 -*-
"""
route() 重构回归测试。

只验证「路由结构与命中层级」，全部用 dry=True，不会真的启动任何软件。

覆盖：
  · Tier 1  精确匹配（打开记事本）
  · Tier 1  包含匹配（打开此电脑、打开记事本吧）
  · Tier 1  模糊匹配（打开计算气）
  · Tier 1.5 剧本（点击确定、全部最小化、通用输入带参数）
  · Tier 1.7 索引（打开桌面）
  · Tier 2  AI（默认环境通常不可用，只要求不崩）
  · 完全不匹配（随便说句话）
  · 复合任务跳 Tier 1
  · emit=None 静默 / emit=print 有输出 / route_verbose 等价 / run_playbook 兼容
  · RouteResult.__bool__ 向后兼容

运行：  .venv\\Scripts\\python.exe _test_route.py
"""
import io
import os
import sys

# 中文命令需要 UTF-8 输出（Windows 控制台默认 GBK 会炸）
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import launcher  # noqa: E402

# 索引是运行时生成的（不进仓库）。刚 clone 下来没有 index.json，
# Tier 1.7 的几条断言就会全崩 —— 这里缺了就自动建一次（约 1.6 秒）。
if not launcher.load_index():
    try:
        import indexer
        indexer.build_index()
        # load_index() 有缓存：上面那次调用已经把空结果缓存住了，
        # 构建完必须 force 重新加载，否则后面断言仍看到空索引。
        launcher.load_index(force=True)
    except Exception as _e:  # noqa: BLE001
        print("  [提示] 自动构建索引失败，Tier 1.7 相关断言会失败：", _e)

PASSED = []
FAILED = []


def check(label, cond, detail=""):
    if cond:
        PASSED.append(label)
    else:
        FAILED.append(f"{label}  {detail}")


# ---------------------------------------------------------------- 输出工具

BAR = "=" * 72


def dump(result, collected=None):
    """打印 RouteResult 的所有字段"""
    print(f"    ok       = {result.ok!r}")
    print(f"    tier     = {result.tier!r}")
    print(f"    matched  = {result.matched!r}")
    print(f"    reason   = {result.reason!r}")
    print(f"    message  = {result.message!r}")
    print(f"    elapsed  = {result.elapsed!r}  ({result.elapsed:.3f}s)")
    print(f"    text     = {result.text!r}")
    print(f"    dry      = {result.dry!r}")
    if collected is not None:
        print(f"    -> emit 输出 {len(collected)} 行")
        for line in collected:
            print(f"       | {line}")


def run_case(idx, title, text, *, expect_ok=None, expect_tier=None,
             expect_matched=None, use_ai=False, verbose=False, show_emit=True):
    """跑一个 case，打印 RouteResult 全部字段并做断言"""
    print()
    print(BAR)
    print(f"[case {idx}] {title}")
    print(f"    输入：{text!r}    dry=True  use_ai={use_ai}")

    collected = []
    if verbose:
        result = launcher.route_verbose(text, APPS, BOOKS, dry=True, use_ai=use_ai)
        print("    模式：route_verbose（emit=print，直接打到屏幕）")
    else:
        result = launcher.route(text, APPS, BOOKS, dry=True, use_ai=use_ai,
                                emit=collected.append)
        print("    模式：route(emit=collected.append)（静默收集）")

    print(" --- RouteResult ---")
    dump(result, collected if (show_emit and not verbose) else None)

    check(f"[{idx}] 返回类型是 RouteResult", isinstance(result, launcher.RouteResult),
          f"实际 {type(result)}")
    check(f"[{idx}] text 字段回填正确", result.text == text, f"实际 {result.text!r}")
    check(f"[{idx}] elapsed 非负", result.elapsed >= 0, f"实际 {result.elapsed}")
    check(f"[{idx}] dry 字段为 True", result.dry is True, f"实际 {result.dry}")
    check(f"[{idx}] message 是字符串", isinstance(result.message, str))
    check(f"[{idx}] reason 是字符串", isinstance(result.reason, str))

    if expect_ok is not None:
        check(f"[{idx}] ok == {expect_ok}", result.ok == expect_ok, f"实际 {result.ok}")
    if expect_tier is not None:
        check(f"[{idx}] tier == {expect_tier}", result.tier == expect_tier,
              f"实际 {result.tier}")
    if expect_matched is not None:
        check(f"[{idx}] matched == {expect_matched!r}",
              result.matched == expect_matched, f"实际 {result.matched!r}")
    return result


# ---------------------------------------------------------------- 主流程

print(BAR)
print("route() 重构测试 —— 全部 dry=True，不会启动任何软件")
print(BAR)

APPS = launcher.load_apps()
BOOKS = launcher.load_playbooks()
print(f"加载应用 {len(APPS)} 个：{', '.join(APPS)}")
print(f"加载剧本 {len(BOOKS)} 个：{', '.join(BOOKS)}")
print(f"索引条目：{len(launcher.load_index())}")
print(f"本地 AI 可用：{launcher.ai_available()}")
check("apps.json 非空", len(APPS) > 0)
check("playbooks.json 非空", len(BOOKS) > 0)
check("index.json 非空", len(launcher.load_index()) > 0)

# --- 1. Tier 1 精确匹配
res_t1_exact = run_case(
    1, "Tier 1 精确匹配：打开记事本", "打开记事本",
    expect_ok=True, expect_tier=1, expect_matched="记事本")
check("[1] reason 是精确匹配", "精确匹配" in res_t1_exact.reason,
      f"实际 {res_t1_exact.reason!r}")
check("[1] message 是 dry 消息", "[dry]" in res_t1_exact.message,
      f"实际 {res_t1_exact.message!r}")

# --- 2. Tier 1 包含匹配
# 注意：「此电脑」是「资源管理器」的别名之一，strip_prefix 去掉「打开」后
#       整句等于别名 → 走的是「精确匹配」。这里只断言 tier 1。
res_t1_in = run_case(
    2, "Tier 1：打开此电脑（资源管理器别名）", "打开此电脑",
    expect_ok=True, expect_tier=1, expect_matched="资源管理器")
check("[2] reason 是匹配描述", "匹配" in res_t1_in.reason,
      f"实际 {res_t1_in.reason!r}")

res_t1_in2 = run_case(
    3, "Tier 1 包含匹配：打开记事本吧", "打开记事本吧",
    expect_ok=True, expect_tier=1, expect_matched="记事本")
check("[3] reason 是包含匹配", "包含匹配" in res_t1_in2.reason,
      f"实际 {res_t1_in2.reason!r}")

# --- 4. Tier 1 模糊匹配
res_t1_fuzzy = run_case(
    4, "Tier 1 模糊匹配：打开计算气（错字）", "打开计算气",
    expect_ok=True, expect_tier=1, expect_matched="计算器")
check("[4] reason 是模糊匹配", "模糊匹配" in res_t1_fuzzy.reason,
      f"实际 {res_t1_fuzzy.reason!r}")

# --- 5. Tier 1.5 剧本
res_t15 = run_case(
    5, "Tier 1.5 剧本：点击确定", "点击确定",
    expect_ok=True, expect_tier=1.5, expect_matched="通用点击",
    show_emit=True)
check("[5] reason 含触发词", "命中" in res_t15.reason, f"实际 {res_t15.reason!r}")

res_t15b = run_case(
    6, "Tier 1.5 剧本（无参）：全部最小化", "全部最小化",
    expect_ok=True, expect_tier=1.5, expect_matched="全部最小化")

res_t15c = run_case(
    7, "Tier 1.5 带参数剧本：输入你好世界", "输入你好世界",
    expect_ok=True, expect_tier=1.5, expect_matched="通用输入")

# --- 8. Tier 1.7 索引
res_t17 = run_case(
    8, "Tier 1.7 索引：打开桌面", "打开桌面",
    expect_ok=True, expect_tier=1.7)
check("[8] matched 为索引条目名", res_t17.matched is not None,
      f"实际 {res_t17.matched!r}")
check("[8] reason 含索引", "索引" in (res_t17.reason or ""),
      f"实际 {res_t17.reason!r}")
check("[8] message 是 dry 消息", "[dry]" in (res_t17.message or ""),
      f"实际 {res_t17.message!r}")

# --- 9. 完全没命中
res_none = run_case(
    9, "完全不匹配：随便说句话", "今天天气不错适合出去走走",
    expect_ok=False, expect_tier=None, expect_matched=None)
check("[9] reason 说明没匹配到", "没有匹配到" in res_none.reason,
      f"实际 {res_none.reason!r}")

# --- 10. 空输入
run_case(10, "空输入", "", expect_ok=False, expect_tier=None)

# --- 11. 复合任务跳过 Tier 1（"打开记事本 然后 打开桌面"）
# 复合任务本身会被 Tier 1.5 的「开记事本」触发词捞到剧本「写字」——这是原逻辑，
# 测试只验证：① Tier 1 确实被跳过 ② emit 里有跳过提示。
res_compound = run_case(
    11, "复合任务跳过 Tier 1：打开记事本 然后 打开桌面", "打开记事本 然后 打开桌面",
    expect_ok=True, expect_tier=1.5, expect_matched="写字")

collected = []
launcher.route("打开记事本 然后 打开桌面", APPS, BOOKS, dry=True, use_ai=False,
               emit=collected.append)
print(f"\n[case 11 附加] emit 收集到 {len(collected)} 行：")
for line in collected:
    print(f"       | {line}")
check("[11] emit 收到「复合任务，跳过 Tier 1」",
      any("复合任务" in l for l in collected), f"实际 {collected!r}")
check("[11] 复合任务跳过了 Tier 1（tier != 1）", res_compound.tier != 1,
      f"实际 {res_compound.tier}")
check("[11] emit 第一行是「输入：xxx」",
      bool(collected) and "输入：" in collected[0], f"实际 {collected[:1]!r}")

# --- 12. emit=None 静默
print()
print(BAR)
print("[case 12] emit=None 必须完全静默")
import contextlib  # noqa: E402
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    quiet_res = launcher.route("打开记事本", APPS, BOOKS, dry=True, use_ai=False)
captured = _buf.getvalue()
print(f"    RouteResult: {quiet_res!s}")
print(f"    静默期间 stdout 捕获长度：{len(captured)}")
dump(quiet_res)
check("[12] emit=None 时 stdout 为空", captured == "", f"实际捕获 {captured!r}")
check("[12] 静默模式下结果依然正确",
      quiet_res.ok is True and quiet_res.tier == 1 and quiet_res.matched == "记事本",
      f"实际 ok={quiet_res.ok} tier={quiet_res.tier} matched={quiet_res.matched!r}")

# --- 13. route_verbose 等价性 + 有输出
print()
print(BAR)
print("[case 13] route_verbose 等价于 emit=print，且返回同样结构")
print(" --- route_verbose 屏幕输出（下面就是用户看到的样子）---")
verb_res = launcher.route_verbose("打开记事本", APPS, BOOKS, dry=True, use_ai=False)
print(" --- 输出结束 ---")
print(" --- RouteResult ---")
dump(verb_res)
check("[13] route_verbose 结果 ok", verb_res.ok is True)
check("[13] route_verbose 结果 tier == 1", verb_res.tier == 1)
check("[13] route_verbose 与 route 结构一致",
      (verb_res.ok, verb_res.tier, verb_res.matched) ==
      (quiet_res.ok, quiet_res.tier, quiet_res.matched))

# --- 14. 向后兼容：RouteResult 当 bool 用
print()
print(BAR)
print("[case 14] 向后兼容：RouteResult 用作 bool")
check("[14] 成功的 RouteResult 为真值", bool(res_t1_exact) is True)
check("[14] 失败的 RouteResult 为假值", bool(res_none) is False)
_old_style = launcher.route("打开记事本", APPS, BOOKS, dry=True, use_ai=False)
check("[14] `if route(...):` 老写法仍然工作", _old_style.ok is True)

# --- 15. run_playbook 默认行为不变（emit 缺省 → print）
print()
print(BAR)
print("[case 15] run_playbook(emit 缺省) 仍然直接 print")
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    pb_ok, pb_msg = launcher.run_playbook(
        "通用点击", BOOKS["通用点击"], {"target": "确定"}, APPS, dry=True)
pb_out = _buf.getvalue()
print(f"    stdout 捕获 {len(pb_out)} 字符：")
for line in pb_out.splitlines():
    print(f"       | {line}")
check("[15] run_playbook 缺省仍是 print 输出", bool(pb_out.strip()))
check("[15] run_playbook 返回 (bool, str)", isinstance(pb_ok, bool) and isinstance(pb_msg, str))
check("[15] dry 下剧本执行成功", pb_ok is True, f"实际 {pb_ok!r} {pb_msg!r}")

# --- 16. as_dict
print()
print(BAR)
print("[case 16] RouteResult.as_dict()")
d = res_t1_exact.as_dict()
print(f"    {d}")
for key in ("ok", "tier", "matched", "reason", "message", "elapsed", "text", "dry"):
    check(f"[16] as_dict 含字段 {key}", key in d, f"实际键 {list(d)}")

# ---------------------------------------------------------------- 汇总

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
