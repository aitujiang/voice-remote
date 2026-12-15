import os
# -*- coding: utf-8 -*-
"""能力表误触发防护测试（针对真实事故回归）"""
import sys, io
# 可移植：用本文件所在目录，clone 到别处也能跑
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
import launcher as L

apps = L.load_apps()
books = L.load_playbooks()
passed = failed = 0

def check(desc, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL {desc}")

print("=" * 70)
print("能力表误触发防护")
print("=" * 70)

# --- 1. 真实事故：错识别不能被兜底到音量 ---
disaster = [
    "打开西罗百版",      # 希沃白板错识 → 曾变成「音量100」
    "开七十多分",        # 环境噪声 → 曾变成「音量70」
    "打开西沃白板",      # 另一种错识
    "打开技术本",
    "打开计识本",
    "请请请请请请语",
    "今天天气不错",
    "啊啊啊啊",
    "看看看看看",
    "开",
]
for t in disaster:
    r = L.route(t, apps, books, dry=True)
    check(f"误触发 音量: {t} → {r.matched}", not (r.tier == 1.25 and r.matched == "音量"))

# --- 2. 正常音量指令必须仍然工作 ---
ok_volume = [
    "音量调大", "音量调小", "大一点", "小一点",
    "大声点", "小声点", "声音大一点", "声音小一点",
    "音量调到70", "音量 70",
]
for t in ok_volume:
    r = L.route(t, apps, books, dry=True)
    check(f"音量指令失效: {t} → tier={r.tier} matched={r.matched}",
          r.tier == 1.25 and r.matched == "音量")

# --- 3. 其它功能不受影响 ---
others = [
    ("打开记事本", 1), ("打开希沃白板", 1), ("看B站", 1),
    ("搜B站 周杰伦", 1.3), ("点击确定", 1.5),
]
for t, want in others:
    r = L.route(t, apps, books, dry=True)
    check(f"回归失败: {t} 期望 tier={want} 实际={r.tier}", r.tier == want)

# --- 4. has_trigger 正确性 ---
cap = L.CAPS.get("音量")
check("has_trigger 音量调大", cap.has_trigger("音量调大"))
check("has_trigger 大一点", cap.has_trigger("大一点"))
check("has_trigger 打开西罗百版应为 False", not cap.has_trigger("打开西罗百版"))
check("has_trigger 开七十多分应为 False", not cap.has_trigger("开七十多分"))

# --- 5. 无 trigger_words 的能力不会被含糊说法命中 ---
from launcher import Capability, CapabilityRegistry
r2 = CapabilityRegistry()
r2.register(Capability("灯", value=50, limit=100, targets=["nonexistent"]))
got = L.match_capability("大一点", r2)
check("无 trigger_words 的能力被含糊说法命中了", got is None)

# --- 6. 有 trigger_words 但没出现也不命中 ---
r3 = CapabilityRegistry()
r3.register(Capability("灯", value=50, limit=100,
                       targets=["nonexistent"], trigger_words=["灯光", "开灯"]))
got = L.match_capability("大一点", r3)
check("trigger_words 未出现却命中了", got is None)

print("=" * 70)
print(f"通过 {passed} 项 / 失败 {failed} 项")
print("=" * 70)
sys.exit(0 if failed == 0 else 1)