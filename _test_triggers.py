import os
# -*- coding: utf-8 -*-
"""voicecore.triggers 测试（不发真实网络，用本地 UDP）"""
import sys
import io
import socket
import threading
import time

# 可移植：用本文件所在目录，clone 到别处也能跑
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from voicecore import triggers as T

passed = failed = 0


def check(desc, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL {desc}  {extra}")


print("=" * 68)
print("极简输入通道测试")
print("=" * 68)

# ---------------------------------------------------------------- 1. 解析
print("\n[1] 指令解析")
cases = [
    ("launch:记事本", "launch", {"app_name": "记事本"}),
    ("search:看B站|周杰伦", "search", {"site": "看B站", "query": "周杰伦"}),
    ("notify:完成", "notify", {"text": "完成"}),
    ("volume_up:10", "volume_up", {"step": 10}),
    ("volume_down:5", "volume_down", {"step": 5}),
    ("打开记事本", "run_text", {"text": "打开记事本"}),
    ("搜B站 周杰伦", "run_text", {"text": "搜B站 周杰伦"}),
    ("1", "launch", {"app_name": "记事本"}),          # 默认编号
    ("2", "launch", {"app_name": "计算器"}),
]
for text, want_a, want_args in cases:
    a, args = T.parse_command(text)
    check(f"解析 {text!r} 动作错: {a}", a == want_a, f"期望 {want_a}")
    if a == want_a:
        check(f"解析 {text!r} 参数错: {args}", args == want_args, f"期望 {want_args}")

# JSON
a, args = T.parse_command('{"action":"launch","args":{"app":"记事本"}}')
check("JSON 动作错", a == "launch", str(a))
check("JSON 参数别名未映射", args == {"app_name": "记事本"}, str(args))

a, args = T.parse_command('{"action":"notify","msg":"嗨"}')
check("JSON msg 别名未映射", args == {"text": "嗨"}, str(args))

# 非法
a, err = T.parse_command("")
check("空指令应失败", a is None)
a, err = T.parse_command("{bad json")
check("坏 JSON 应失败", a is None)
a, args = T.parse_command("{bad json")
check("坏 JSON 应给原因", isinstance(args, str) and len(args) > 0)

# ---------------------------------------------------------------- 2. 白名单
print("\n[2] 白名单")
for bad in ("kill", "eval", "shutdown", "__init__", "os.system"):
    r = T.execute(f"{bad}:x")
    check(f"危险动作 {bad} 未被拒", not r.ok and r.code == "UNKNOWN_ACTION",
          f"{r.ok} {r.code}")
print("    kill/eval/shutdown/__init__/os.system 全部被拒")

# ---------------------------------------------------------------- 3. 执行
print("\n[3] 执行（dry）")
from voicecore.api import VoiceAPI
api = VoiceAPI(dry=True)

r = T.execute("launch:记事本", api=api)
check("launch 失败", r.ok, r.error)

r = T.execute("search:看B站|周杰伦", api=api)
check("search 失败", r.ok, r.error)
check("search URL 不对", "bilibili" in str(r.value), str(r.value)[:60])

r = T.execute("打开记事本", api=api)
check("自然语言失败", r.ok, r.error)

r = T.execute("1", api=api)
check("编号 1 失败", r.ok, r.error)

r = T.execute("volume_up:10", api=api)
check("volume_up 失败", r.ok, r.error)

# ---------------------------------------------------------------- 4. UDP 实收
print("\n[4] UDP 实际收发")
try:
    udp = T.UdpTrigger(port=18768, bind_ip="127.0.0.1", api=api).start()
    time.sleep(0.3)

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto("launch:记事本".encode("utf-8"), ("127.0.0.1", 18768))
    time.sleep(0.6)
    check("UDP 未收到并执行", udp.count >= 1, f"count={udp.count}")

    s.sendto("search:看B站|周杰伦".encode("utf-8"), ("127.0.0.1", 18768))
    time.sleep(0.6)
    check("UDP 第二条未执行", udp.count >= 2, f"count={udp.count}")

    # 非法动作
    s.sendto(b"kill:notepad", ("127.0.0.1", 18768))
    time.sleep(0.6)
    check("UDP 未处理非法动作", udp.count >= 3, f"count={udp.count}")

    s.close()
    udp.stop()
    print(f"    UDP 收到并处理 {udp.count} 条")
except Exception as e:
    check(f"UDP 测试异常: {type(e).__name__}: {e}", False)

# ---------------------------------------------------------------- 5. 串口工具
print("\n[5] 串口工具函数")
ports = T.SerialTrigger.list_ports()
check("list_ports 未返回列表", isinstance(ports, list), str(type(ports)))
print(f"    检测到串口：{ports if ports else '（无）'}")
guess = T.SerialTrigger.guess_port()
check("guess_port 返回值类型错", guess is None or isinstance(guess, str), str(guess))

# pyserial 是否装了
try:
    import serial  # noqa: F401
    print("    pyserial: 已安装")
    ser_ok = True
except ImportError:
    print("    pyserial: 未安装（串口功能会提示安装）")
    ser_ok = False

if ser_ok:
    # 用 pty 模拟不现实，只验证构造不崩
    st = T.SerialTrigger(port=None, bindings={}, api=api)
    check("SerialTrigger 构造失败", st is not None)

# ---------------------------------------------------------------- 6. 自定义 bindings
print("\n[6] 自定义编号绑定")
b = {"9": "launch:计算器", "10": "notify:自定义"}
a, args = T.parse_command("9", b)
check("自定义编号 9 失败", a == "launch" and args == {"app_name": "计算器"}, f"{a} {args}")
a, args = T.parse_command("10", b)
check("自定义编号 10 失败", a == "notify" and args == {"text": "自定义"}, f"{a} {args}")

print()
print("=" * 68)
print(f"通过 {passed} 项 / 失败 {failed} 项")
print("=" * 68)
sys.exit(0 if failed == 0 else 1)
