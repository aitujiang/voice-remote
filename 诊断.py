# -*- coding: utf-8 -*-
"""一键诊断：检查语音助手运行环境"""
import os
import sys
import json
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)


def line(k, v):
    print(f"  {k:<22} {v}")


def main():
    print("=" * 60)
    print("  语音助手 诊断")
    print("=" * 60)
    print()

    line("当前目录", os.getcwd())
    line("Python", sys.version.split()[0])
    line("解释器", sys.executable)

    # 是否管理员
    try:
        import ctypes
        admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        admin = False
    line("权限", "⚠ 管理员（部分应用会拒绝启动）" if admin else "✅ 普通用户")

    # 依赖
    print()
    mods = ["psutil", "win32gui", "pycaw", "keyboard", "sounddevice",
            "soundfile", "faster_whisper"]
    for m in mods:
        try:
            __import__(m)
            line(m, "OK")
        except Exception as e:
            line(m, f"缺失 {type(e).__name__}")

    # 索引
    print()
    try:
        with open(os.path.join(BASE, "index.json"), encoding="utf-8") as f:
            d = json.load(f)
        line("索引条目", f"{len(d.get('items', []))} 项")
    except Exception as e:
        line("索引", f"读取失败 {e}")

    # 配置
    print()
    try:
        with open(os.path.join(BASE, "apps.json"), encoding="utf-8") as f:
            env = json.load(f).get("_环境", {})
        line("hold_key", env.get("hold_key"))
        line("exit_key", env.get("exit_key"))
        line("mic_device", env.get("mic_device"))
        line("prelaunch", env.get("prelaunch"))
        line("activate_only", env.get("activate_only"))
    except Exception as e:
        line("apps.json", f"读取失败 {e}")

    # 路由测试
    print()
    print("  路由测试（dry run）：")
    import launcher as L
    apps = L.load_apps()
    books = L.load_playbooks()
    for t in ["记事本", "下载", "写字"]:
        try:
            r = L.route(t, apps, books, dry=True)
            print(f"    {t:<10} {'通过' if r else '失败'}")
        except Exception as e:
            print(f"    {t:<10} 异常 {e}")

    # 麦克风
    print()
    try:
        import sounddevice
        line("录音设备数", len(sounddevice.query_devices()))
        line("默认输入序号", sounddevice.default.device[0])
    except Exception as e:
        line("录音", f"不可用 {e}")

    # 模型
    print()
    mp = os.path.join(BASE, "models")
    if os.path.isdir(mp):
        n = sum(len(files) for _r, _d, files in os.walk(mp))
        line("模型目录", f"{mp} ({n} 个文件)")
    else:
        line("模型目录", "不存在")

    print()
    print("=" * 60)
    print("  诊断结束")
    print("=" * 60)


if __name__ == "__main__":
    main()
    try:
        input("\n按回车关闭...")
    except Exception:
        pass
