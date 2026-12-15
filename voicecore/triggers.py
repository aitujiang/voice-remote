# -*- coding: utf-8 -*-
"""voicecore.triggers —— 极简输入通道（UDP + USB 串口）

===============================================================================
给谁用
===============================================================================

单片机 / 开发板 / 别的程序想「一句话触发一个动作」，但不想学 HTTP、不想带令牌、
不想配 IP。这个模块提供两条最省事的通道：

  ① UDP  —— 适合 WiFi 场景，距离远，代码 3 行
  ② 串口 —— 适合 USB 直连，距离 2-5 米，代码 6 行（print 就行）

两条通道共用同一套指令格式和同一个分发器。

===============================================================================
指令格式（按优先级自动识别）
===============================================================================

    "launch:记事本"             → VoiceAPI.launch(app_name="记事本")
    "search:看B站|周杰伦"        → VoiceAPI.search(site="看B站", query="周杰伦")
    "volume_up:10"              → VoiceAPI.volume_up(step=10)
    "notify:完成"               → VoiceAPI.notify(text="完成")
    "打开记事本"                 → VoiceAPI.run_text("打开记事本")   ← 中文自动走路由
    "1"                         → 查 bindings 里的编号 1
    '{"action":"launch","args":{"app":"记事本"}}'  → JSON

===============================================================================
ESP32 端示例
===============================================================================

UDP（WiFi）：
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.sendto("launch:记事本".encode("utf-8"), ("192.168.1.3", 8768))

串口（USB）：
    print("launch:记事本")     # 就这么一行

===============================================================================
电脑端启动
===============================================================================

    python -m voicecore.triggers                    # UDP 8768 + 自动找串口
    python -m voicecore.triggers --udp-port 8768
    python -m voicecore.triggers --serial COM3
    python -m voicecore.triggers --no-serial        # 只开 UDP
"""

import json
import socket
import threading
import time

# 允许通过触发器调用的动作（不含 kill）
ALLOWED_ACTIONS = {
    "launch", "search", "set_volume", "volume_up", "volume_down",
    "press", "notify", "stop", "playbook", "run_text", "set_level",
}

# 参数别名（同 esp_bridge）
ARG_ALIASES = {
    "launch": {"app": "app_name", "name": "app_name"},
    "search": {"site": "site", "app": "site", "q": "query", "cat": "category"},
    "notify": {"msg": "text", "message": "text"},
    "press": {"key": "keys"},
    "playbook": {"action": "name", "book": "name"},
}

# 动作名 → 位置参数名（用于 "launch:记事本" 这种冒号写法）
POSITIONAL = {
    "launch": ["app_name"],
    "search": ["site", "query"],
    "notify": ["text"],
    "press": ["keys"],
    "volume_up": ["step"],
    "volume_down": ["step"],
    "set_volume": ["value"],
    "playbook": ["name"],
    "run_text": ["text"],
}

# 默认编号绑定（可被 bindings 文件覆盖）
DEFAULT_BINDINGS = {
    "1": "launch:记事本",
    "2": "launch:计算器",
    "3": "notify:按下了按钮3",
}


# ================================================================ 指令解析

def parse_command(text, bindings=None):
    """把一行文本解析成 (action, args_dict)。解析失败返回 (None, 错误说明)。"""
    if not text:
        return None, "空指令"
    s = text.strip()
    if not s:
        return None, "空指令"

    b = bindings if bindings is not None else DEFAULT_BINDINGS

    # ① 编号 → 查表（允许递归一层）
    if s in b and isinstance(b[s], str) and b[s] != s:
        return parse_command(b[s], {})

    # ② JSON
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            action = obj.get("action") or obj.get("do") or ""
            args = obj.get("args") or {k: v for k, v in obj.items()
                                       if k not in ("action", "do", "args")}
            if not action:
                return None, "JSON 缺 action"
            return action, _normalize(action, args)
        except Exception as e:
            return None, f"JSON 解析失败：{e}"

    # ③ 冒号动作写法
    if ":" in s or "：" in s:
        head, _, tail = s.replace("：", ":", 1).partition(":")
        head = head.strip()
        tail = tail.strip()
        if head in POSITIONAL:
            names = POSITIONAL[head]
            parts = [p.strip() for p in tail.split("|")] if "|" in tail else [tail]
            args = {}
            for i, name in enumerate(names):
                if i < len(parts) and parts[i] != "":
                    args[name] = parts[i]
            # 数字参数转 int
            if head in ("volume_up", "volume_down", "set_volume") and args:
                k = list(args)[0]
                try:
                    args[k] = int(args[k])
                except Exception:
                    args.pop(k)
            return head, args

        # ⚠ 安全关键的分支：
        # 冒号前看起来像一个「动作标识符」（纯 ASCII，不含空格），
        # 但它不在允许列表里 —— 必须**明确拒绝**，绝不能退化成自然语言。
        #
        # 曾经的真实漏洞：`kill:notepad` 因为 head 不在 POSITIONAL 里，
        # 一路落到「④ 当自然语言」，然后 run_text("kill:notepad")
        # 被路由的包含匹配命中「记事本」（alias 里有 notepad）→ 真的打开了记事本。
        # 也就是说：破坏性动作名没被拦，反而变成了一次合法启动。
        if head and head.isascii() and not any(c.isspace() for c in head):
            return None, f"不允许的动作：{head}（允许：{'/'.join(sorted(ALLOWED_ACTIONS))}）"

    # ④ 其它一律当自然语言，走路由
    return "run_text", {"text": s}


def _normalize(action, args):
    alias = ARG_ALIASES.get(action) or {}
    out = {}
    for k, v in (args or {}).items():
        out[alias.get(str(k), str(k))] = v
    return out


def execute(text, bindings=None, api=None):
    """解析并执行一条指令，返回 Result。"""
    from voicecore.result import Result
    action, args = parse_command(text, bindings)
    if action is None:
        msg = str(args)
        # 语义区分：被白名单拒 → UNKNOWN_ACTION；格式坏 → BAD_ARGS
        code = "UNKNOWN_ACTION" if "不允许的动作" in msg else "BAD_ARGS"
        return Result.fail(msg, code, raw=text)
    if action not in ALLOWED_ACTIONS:
        return Result.fail(f"不允许的动作：{action}", "UNKNOWN_ACTION",
                           allowed=sorted(ALLOWED_ACTIONS), raw=text)
    if api is None:
        from voicecore.api import VoiceAPI
        api = VoiceAPI()
    fn = getattr(api, action, None)
    if fn is None:
        return Result.fail(f"接口未实现：{action}", "UNKNOWN_ACTION")
    try:
        return fn(**args)
    except TypeError as e:
        return Result.fail(f"参数不对：{e}", "BAD_ARGS", action=action, args=args)
    except Exception as e:
        return Result.fail(f"执行异常：{e}", "INTERNAL", action=action)


# ================================================================ UDP

class UdpTrigger:
    """监听 UDP 端口，收到一句话就执行。"""

    def __init__(self, port=8768, bind_ip="0.0.0.0", bindings=None, api=None):
        self.port = port
        self.bind_ip = bind_ip
        self.bindings = bindings
        self.api = api
        self._sock = None
        self._thread = None
        self._running = False
        self.count = 0

    def start(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.bind_ip, self.port))
        self._sock.settimeout(1.0)
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def _loop(self):
        while self._running:
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                text = data.decode("utf-8", "replace").strip()
                r = execute(text, self.bindings, self.api)
                self.count += 1
                print(f"  [UDP {addr[0]}] {text!r} → {'OK' if r.ok else 'XX'} "
                      f"{r.error or r.value}", flush=True)
            except Exception as e:
                print(f"  [UDP] 处理异常：{e}", flush=True)

    def stop(self):
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass


# ================================================================ 串口

class SerialTrigger:
    """监听 USB 串口，每读到一行就执行。"""

    def __init__(self, port=None, baud=115200, bindings=None, api=None,
                 timeout=1.0):
        self.port = port
        self.baud = baud
        self.bindings = bindings
        self.api = api
        self.timeout = timeout
        self._ser = None
        self._thread = None
        self._running = False
        self.count = 0

    @staticmethod
    def list_ports():
        """列出可用串口（需要 pyserial）。"""
        try:
            from serial.tools import list_ports
            return [(p.device, p.description) for p in list_ports.comports()]
        except ImportError:
            return []
        except Exception:
            return []

    @staticmethod
    def guess_port():
        """猜一个像 ESP32 的串口（CH340/CP210x/USB Serial）。"""
        key = ("ch340", "cp210", "usb-serial", "usb serial", "silicon", "wch")
        for dev, desc in SerialTrigger.list_ports():
            d = (desc or "").lower()
            if any(k in d for k in key):
                return dev
        ports = SerialTrigger.list_ports()
        return ports[0][0] if ports else None

    def start(self):
        import serial  # 只有真正要用串口时才要求装 pyserial
        port = self.port or self.guess_port()
        if not port:
            raise RuntimeError("没有找到串口（插好 USB 线，或用 --serial COM3 指定）")
        self.port = port
        self._ser = serial.Serial(port, self.baud, timeout=self.timeout)
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def _loop(self):
        while self._running:
            try:
                raw = self._ser.readline()
                if not raw:
                    continue
                text = raw.decode("utf-8", "replace").strip()
                if not text:
                    continue
                r = execute(text, self.bindings, self.api)
                self.count += 1
                print(f"  [串口] {text!r} → {'OK' if r.ok else 'XX'} "
                      f"{r.error or r.value}", flush=True)
            except Exception:
                if not self._running:
                    break
                time.sleep(0.2)

    def stop(self):
        self._running = False
        if self._ser:
            try:
                self._ser.close()
            except Exception:
                pass


# ================================================================ 命令行

def main():
    import argparse
    ap = argparse.ArgumentParser(description="极简输入通道：UDP + USB 串口")
    ap.add_argument("--udp-port", type=int, default=8768)
    ap.add_argument("--no-udp", action="store_true")
    ap.add_argument("--serial", default=None, help="串口名，如 COM3")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--no-serial", action="store_true")
    ap.add_argument("--bindings", default=None, help="编号绑定 JSON 文件")
    args = ap.parse_args()

    bindings = None
    if args.bindings:
        try:
            with open(args.bindings, "r", encoding="utf-8-sig") as f:
                bindings = json.load(f)
        except Exception as e:
            print(f"读取 bindings 失败：{e}")

    print()
    print("=" * 62)
    print("  极简输入通道")
    print("=" * 62)

    udp = ser = None

    if not args.no_udp:
        try:
            udp = UdpTrigger(port=args.udp_port, bindings=bindings).start()
            print(f"  UDP 已启动：0.0.0.0:{args.udp_port}")
            print(f'    单片机发：sock.sendto(b"launch:记事本", ("本机IP", {args.udp_port}))')
        except Exception as e:
            print(f"  UDP 启动失败：{e}")

    if not args.no_serial:
        try:
            ser = SerialTrigger(port=args.serial, baud=args.baud,
                                bindings=bindings).start()
            print(f"  串口已启动：{ser.port} @ {args.baud}")
            print('    单片机发：print("launch:记事本")')
        except ImportError:
            print("  串口跳过：未安装 pyserial（pip install pyserial）")
        except Exception as e:
            print(f"  串口跳过：{e}")

    print()
    print("  指令格式：")
    print("    launch:记事本        打开程序")
    print("    search:看B站|周杰伦   搜索")
    print("    volume_up:10         音量+10")
    print("    打开记事本            自然语言")
    print("    1                    编号（默认 1=记事本）")
    print()
    print("  按 Ctrl+C 停止")
    print("=" * 62)
    print()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        if udp:
            udp.stop()
        if ser:
            ser.stop()


if __name__ == "__main__":
    main()
