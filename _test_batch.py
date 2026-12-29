# -*- coding: utf-8 -*-
"""_test_batch.py —— 多条指令（/// 分隔）的拆分规则测试

批量执行本身走 /api/text/batch（用真服务测）；这里测纯函数与常量，
保证拆分规则不会被改坏。
"""
import sys
import os
import io

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import lan_voice as LV

PASS = 0
FAIL = 0
FAILS = []


def ok(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append("%s  %s" % (name, detail))


def section(t):
    print("\n[%s]" % t)


section("拆分：/// 分隔")
ok("3 条", LV._split_batch("打开b站///点击我的///点击收藏") == ["打开b站", "点击我的", "点击收藏"])
ok("2 条带空格", LV._split_batch("打开b站 /// 点击我的") == ["打开b站", "点击我的"])
ok("空段忽略", LV._split_batch("打开b站///  ///点击我的") == ["打开b站", "点击我的"])
ok("全空段 → []", LV._split_batch("///") == [])
ok("前导 ///", LV._split_batch("///打开b站") == ["打开b站"])
ok("尾随 ///", LV._split_batch("打开b站///") == ["打开b站"])
ok("单条无分隔", LV._split_batch("打开记事本") == ["打开记事本"])
ok("单条带 //", LV._split_batch("打开b站//点我") == ["打开b站//点我"],
   str(LV._split_batch("打开b站//点我")))

section("单个 / 不拆（URL / 路径保护）")
ok("URL 里的 /", LV._split_batch("打开 https://www.bilibili.com/video/BV1xx/ 点击我的") ==
   ["打开 https://www.bilibili.com/video/BV1xx/ 点击我的"])
ok("路径里的 \\", LV._split_batch(r"打开 D:\a\b\c.txt") == [r"打开 D:\a\b\c.txt"])
ok("单斜杠不拆", LV._split_batch("打开b站/点击我的") == ["打开b站/点击我的"])

section("边界")
ok("非字符串 → []", LV._split_batch(None) == [])
ok("空字符串 → []", LV._split_batch("") == [])
ok("全空白 → []", LV._split_batch("   ") == [])
ok("常量上限 = 10", LV.BATCH_MAX_STEPS == 10, LV.BATCH_MAX_STEPS)
ok("分隔符 = ///", LV.BATCH_SEP == "///", repr(LV.BATCH_SEP))
long_text = "///".join("指令%d" % i for i in range(15))
ok("拆分不截断（截断在接口层）", len(LV._split_batch(long_text)) == 15)

print()
print("=" * 60)
print("  _test_batch：通过 %d 项 / 失败 %d 项" % (PASS, FAIL))
if FAILS:
    print("  失败明细：")
    for f in FAILS:
        print("    -", f)
    sys.exit(1)
print("  ✅ 全部通过")
