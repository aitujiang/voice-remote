# -*- coding: utf-8 -*-
"""
软件信息查询工具
用途：为"语音控制软件启动"项目收集目标软件的关键信息

功能：
  1. 查询已运行软件的 exe 路径、进程名、窗口标题、句柄
  2. 查询注册表中的 URI scheme（协议），用于最稳定的启动方式
  3. 交互式：输入软件名即可查询

用法：
  python software_info.py            进入交互模式（推荐）
  python software_info.py 抖音       直接查询
  python software_info.py --all      列出当前所有可见窗口（帮你想关键字）
"""

import os
import sys
import time
import winreg

try:
    import psutil
except ImportError:
    print("缺少依赖 psutil，请先运行：pip install psutil pywin32")
    sys.exit(1)

try:
    import win32gui
except ImportError:
    print("缺少依赖 pywin32，请先运行：pip install psutil pywin32")
    sys.exit(1)


W = 20  # 输出对齐宽度


# ---------------------------------------------------------------- 进程相关

def iter_processes():
    """安全遍历所有进程，逐个 yield 信息字典"""
    for proc in psutil.process_iter(['pid', 'name', 'exe']):
        try:
            yield proc.info
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


def find_exe_paths(keyword):
    """查找 exe 完整路径，返回去重列表"""
    kw = keyword.lower()
    found = []
    for info in iter_processes():
        name = (info.get('name') or '').lower()
        exe = info.get('exe') or ''
        if kw in name and exe:
            found.append(os.path.normpath(exe))
    return list(dict.fromkeys(found))


def find_process_names(keyword):
    """查找匹配的进程名，返回去重列表"""
    kw = keyword.lower()
    names = []
    for info in iter_processes():
        name = info.get('name') or ''
        if kw in name.lower():
            names.append(name)
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------- 窗口相关

def list_windows(keyword):
    """枚举可见顶层窗口，返回 [(标题, hwnd, pid)]"""
    kw = keyword.lower()
    result = []

    def callback(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title and kw in title.lower():
                # 有些窗口取不到 pid，容错
                try:
                    _, pid = win32gui.GetWindowThreadProcessId(hwnd)
                except Exception:
                    pid = 0
                result.append((title, hwnd, pid))
        return True

    win32gui.EnumWindows(callback, None)
    return result


def list_all_windows():
    """列出所有可见且有标题的窗口（帮用户找关键字）"""
    result = []

    def callback(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title and title.strip():
                try:
                    _, pid = win32gui.GetWindowThreadProcessId(hwnd)
                    pname = psutil.Process(pid).name()
                except Exception:
                    pname = "?"
                result.append((title, pname, hwnd))
        return True

    win32gui.EnumWindows(callback, None)
    return result


# ---------------------------------------------------------------- 注册表

def find_uri_schemes(keyword):
    """
    在 HKEY_CLASSES_ROOT 下查找协议注册。
    真正的 URI scheme 是"子键"（如 douyin、bilibili），不是值。
    返回 [(协议名, 打开命令)]
    """
    kw = keyword.lower()
    result = []
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "") as root:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1

                if not sub or ' ' in sub:
                    continue
                if kw not in sub.lower():
                    continue

                # 必须存在 shell\open\command 才算真协议
                cmd_path = sub + r"\shell\open\command"
                try:
                    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, cmd_path) as k:
                        cmd, _ = winreg.QueryValueEx(k, "")
                        result.append((sub, cmd))
                except OSError:
                    continue
    except OSError as e:
        return [("注册表读取失败", str(e))]
    return result


# ---------------------------------------------------------------- 输出

def line(k, v):
    text = str(v)
    parts = text.split("\n")
    print(f"{k:<{W}} : {parts[0]}")
    for p in parts[1:]:
        print(f"{'':<{W}}   {p}")


def query(keyword):
    """查询并打印一个软件的全部信息"""
    print("=" * 78)
    print(f"  查询：{keyword}")
    print("=" * 78)

    exes = find_exe_paths(keyword)
    procs = find_process_names(keyword)
    wins = list_windows(keyword)
    uris = find_uri_schemes(keyword)

    line("是否正在运行", "是" if procs else "否  （先手动打开软件再查询，否则路径查不到）")
    line("进程名", " | ".join(procs) if procs else "未找到")
    line("exe 路径", "\n".join(exes) if exes else "未找到")

    if wins:
        line("窗口标题", " | ".join(t for t, _, _ in wins))
        line("窗口句柄", " | ".join(str(h) for _, h, _ in wins))
    else:
        line("窗口标题", "未找到")
        line("窗口句柄", "未找到")

    if uris:
        line("URI scheme", "\n".join(f"{s}  ->  {c}" for s, c in uris))
    else:
        line("URI scheme", "未找到（该软件没有注册协议，只能用 exe 路径启动）")

    print("-" * 78)
    print("  提示：")
    print("    · 启动耗时、重复启动行为 需要手动测试（见下方菜单 3）")
    print("    · 有 URI scheme 的话，优先用它启动，最稳定")
    print("=" * 78)
    print()


def test_launch(exe_path):
    """测试启动耗时：仅测量进程出现的时间，不做真实点击"""
    print(f"  测试启动：{exe_path}")
    print("  3 秒后开始计时...")
    time.sleep(3)

    target = os.path.basename(exe_path).lower()

    def running():
        for info in iter_processes():
            if (info.get('name') or '').lower() == target:
                return True
        return False

    if running():
        print("  ⚠ 该软件已在运行，测不出冷启动耗时。请先完全退出它。")
        return

    start = time.time()
    try:
        os.startfile(exe_path)
    except Exception as e:
        print(f"  ✗ 启动失败：{e}")
        return

    print("  已发出启动命令，等待进程出现...")
    while time.time() - start < 60:
        if running():
            cost = time.time() - start
            print(f"  ✓ 进程出现耗时：{cost:.2f} 秒")
            print("    （这只是进程创建时间，窗口真正可交互通常还要更久）")
            return
        time.sleep(0.05)

    print("  ✗ 60 秒内未检测到进程")


# ---------------------------------------------------------------- 主流程

def print_all_windows():
    print("=" * 78)
    print("  当前所有可见窗口（用标题里的关键词去查询）")
    print("=" * 78)
    for title, pname, hwnd in list_all_windows():
        t = title if len(title) <= 50 else title[:47] + "..."
        print(f"  {t:<52}  [{pname}]")
    print("=" * 78)
    print()


def interactive():
    print()
    print("=" * 78)
    print("  软件信息查询工具")
    print("=" * 78)
    print("  1. 查询软件信息（先手动打开该软件，再查）")
    print("  2. 列出当前所有窗口（帮你想关键字）")
    print("  3. 测试某 exe 的冷启动耗时")
    print("  0. 退出")
    print("=" * 78)

    while True:
        try:
            choice = input("\n请选择 [1/2/3/0]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if choice == "1":
            kw = input("输入软件关键字（如：抖音 / douyin / edge）: ").strip()
            if kw:
                query(kw)

        elif choice == "2":
            print_all_windows()

        elif choice == "3":
            exe = input("输入 exe 完整路径: ").strip().strip('"')
            if exe and os.path.isfile(exe):
                test_launch(exe)
            else:
                print("  ✗ 路径不存在，请检查（可以带引号粘贴）")

        elif choice == "0":
            break
        else:
            print("  无效选择")


def main():
    args = sys.argv[1:]

    if not args:
        interactive()
        return

    if args[0] == "--all":
        print_all_windows()
        return

    for kw in args:
        query(kw)


if __name__ == "__main__":
    main()
