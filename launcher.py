# -*- coding: utf-8 -*-
"""
语音启动器 —— 薄入口

真正的实现全部在 voicecore/ 包里（见 voicecore/__init__.py 的分层说明）。
本文件只负责：
  1. 兼容导出：把 voicecore 的全部名字重新挂到 launcher 模块上，
     老的 `import launcher as L; L.route(...)` / `from launcher import transcribe`
     一行都不用改（lan_voice.py、_voice_test.py、诊断.py 都靠这个）。
  2. 常驻/交互循环（热键线程、混合模式、常驻守护）
  3. CLI 参数解析 main()

路由层次：
  Tier 1.3  搜索（"搜B站 周杰伦"）       0 次模型
  Tier 1.25 能力（"音量调到70"）         0 次模型
  Tier 1    应用（"打开记事本"）         0 次模型
  Tier 1.5  剧本（"点击确定"）           0 次模型
  Tier 1.7  索引（"打开桌面"）           0 次模型
  Tier 2    本地 AI 分类兜底             1 次模型（可选）

用法：
  python launcher.py                  交互模式（文字）
  python launcher.py --voice          语音模式
  python launcher.py 打开b站          单次执行
  python launcher.py --dry 工作模式   试运行，不真执行
  python launcher.py --list           列出全部
  python launcher.py --check          检查环境和依赖
"""
import os
import sys
import time
import uuid

# ================================================================ 日志 + 事件
#
# 控制台通道逐字保持原 print 的格式（voicecore.log 的 ConsoleHandler 不加前缀），
# 文件通道额外落到 logs/voice_YYYYMMDD.log。
# emit 是「一次发射、两个出口」：既发结构化事件给桌面 UI，又按原格式打到屏幕。
from voicecore.log import get_logger, setup_logging   # noqa: E402
from voicecore.event_bus import emit                  # noqa: E402

log = get_logger("launcher")


def _SID():
    """给语音会话生成一个会话 id（UI 用它把同一次交互的事件串起来）。"""
    return uuid.uuid4().hex[:12]

# ================================================================ 兼容导出
#
# 这些名字以前都直接定义在 launcher.py 里，现在搬到 voicecore 各模块。
# 为了让 lan_voice.py / _test_*.py / 诊断.py / _voice_test.py 等外部调用方
# 完全不用改，这里把它们原样重新导出到 launcher 的命名空间。

from voicecore.config import engine             # noqa: E402,F401
from voicecore.config import *                   # noqa: E402,F401,F403
from voicecore.text import *                     # noqa: E402,F401,F403
from voicecore.safety import *                   # noqa: E402,F401,F403
from voicecore.actions import *                  # noqa: E402,F401,F403
from voicecore.matching import *                 # noqa: E402,F401,F403
from voicecore.capabilities import *             # noqa: E402,F401,F403
from voicecore.router import *                   # noqa: E402,F401,F403
from voicecore.audio import *                    # noqa: E402,F401,F403

# `import *` 不会带出下划线开头的名字，但测试和外部代码确实在用，单独导出。
from voicecore.config import (                   # noqa: E402,F401
    BASE_DIR, CONFIG_PATH, PLAYBOOK_PATH, load_json, fill,
)
from voicecore.text import (                     # noqa: E402,F401
    COMPOUND_MARKERS, PREFIXES,
    _T2S_PAIRS, _T2S_MAP,
    HOMOPHONE_FIX, _HOMOPHONE_ORDER, _HOMOPHONE_T2S, _HOMOPHONE_T2S_TABLE,
    _NEAR_NONSENSE,
)
from voicecore.safety import (                   # noqa: E402,F401
    _ABORT, HEARTBEAT, HEARTBEAT_MAX_IDLE, SAFE_VOLUME, Heartbeat,
)
from voicecore.actions import (                  # noqa: E402,F401
    _volume_state, _volume_candidates,
    _get_volume_state,
    _m_startfile, _m_popen, _m_explorer, _m_explorer_q,
    _m_shellexec, _m_cmdstart, _m_task,
    _win_titles, _win_map, _proc_set, _proc_cmdline_has, _related,
    _still_alive, _is_bad_window, _has_related_process,
    _wait_main_window, _main_hwnd, _find_evidence, _changed_for, _changed,
    _is_activate_only, _tray_activate,
    _explorer_windows, _explorer_hwnds, _error_dialogs,
    _open_folder, _shellexec_open, _resolve_window,
    _wait_process, _IGNORE_CLASSES, _BAD_WINDOW_PAT,
    LAUNCH_METHODS, ACTIONS,
    _launch_specs, _resolve_exe, _version_key, _do_launch,
)
from voicecore.matching import (                 # noqa: E402,F401
    _AI, INDEX_PATH, _INDEX,
    SEARCH_VERBS, SEARCH_MIDDLE, _SEP_RE, _strip_sep,
    SEARCH_INTENT_WORDS, NOISE_WORDS, WILLING_WORDS, RESIDUE_RE,
    WEAK_EDGE_WORDS,
    _site_index, _cut_site, _extra_tails, _clean_residue,
    _peel_once, _peel, _take_cat, _find_site_anywhere,
    _extract_query, _split_cat_from,
    _clean_query,
)
from voicecore.capabilities import (             # noqa: E402,F401
    CAP_SCALAR, CAP_BOOL, CAP_TRIGGER,
    RISK_SAFE, RISK_GUARDED, RISK_DANGER,
    ScalarLevel, Capability, CapabilityRegistry, CAPS, EXECUTORS,
    _init_capabilities, _placeholder_capabilities, _exec_volume,
    _emit_maker,
    _REL_UP_WORDS, _REL_DOWN_WORDS, _SET_PREFIXES, _NUM_SUFFIXES,
    _NUM_RE, _CN_DIGITS, _cn_number, _parse_amount, _find_rel_word,
    _guess_sole_scalar,
)
from voicecore.router import (                   # noqa: E402,F401
    RouteResult, run_playbook, route, route_verbose,
)
from voicecore.audio import (                    # noqa: E402,F401
    _WHISPER, _pick_mic, _probe_device, _resolve_mic, _highpass,
    record_audio, record_audio_quiet, build_prompt, fix_homophones,
    _is_hallucination, transcribe, beep,
)


# ================================================================ 语音循环
#
# 语音输入循环也是入口层：要等待用户按回车 / 按住热键，
# 核心的录音与识别在 voicecore.audio。

def voice_loop(apps, books, dry=False):
    print()
    print("=" * 70)
    log.info("  语音模式")
    log.info("  每次回车 = 录一句话；输入 q 退出")
    print("=" * 70)

    while True:
        try:
            cmd = input("\n[回车录音 / q 退出] ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if cmd.lower() in ("q", "quit", "exit"):
            break

        wav = record_audio()
        if not wav:
            log.info("  没录到有效语音")
            continue

        text = transcribe(wav)
        try:
            os.remove(wav)
        except Exception:
            pass

        if not text:
            log.error("  识别失败，再说一次")
            emit.session(_SID(), "asr", ok=False)
            continue

        emit.session(_SID(), "asr", ok=True, text=text)
        emit.log("info", f"  识别结果：「{text}」")
        route_verbose(text, apps, books, dry)


def voice_hotkey_loop(apps, books, dry=False):
    """按住 hotkey（默认 F9）说话，松开结束"""
    try:
        import keyboard
    except ImportError:
        log.info("  缺少 keyboard（pip install keyboard）")
        return

    hold_key = get_env().get("hold_key", "f9")
    exit_key = get_env().get("exit_key", "f12")

    print()
    print("=" * 70)
    print(f"  语音模式（按住 {hold_key.upper()} 说话）")
    print(f"  按住 [{hold_key}] 说话，松开自动停止并识别")
    print(f"  说话时按住 [{(get_env().get('minor_key') or 'f10').upper()}] = 少数模式（可打开代码/安装包/压缩包）")
    print(f"  按 [{exit_key}] 退出")
    print("=" * 70)

    # 等提示音/用户准备
    time.sleep(0.3)

    while True:
        try:
            # 等按下
            if not keyboard.is_pressed(exit_key):
                pass
            # 阻塞等待 hold_key 按下
            while True:
                if keyboard.is_pressed(exit_key):
                    log.info("  退出")
                    return
                if keyboard.is_pressed(hold_key):
                    break
                time.sleep(0.02)

            wav = record_audio()
            if not wav:
                log.info("  （太短或没录到）")
                continue

            text = transcribe(wav)
            try:
                os.remove(wav)
            except Exception:
                pass

            if not text:
                log.error("  识别失败")
                emit.session(_SID(), "asr", ok=False)
                continue

            emit.session(_SID(), "asr", ok=True, text=text)
            emit.log("info", f"  识别：「{text}」")
            route_verbose(text, apps, books, dry)
            print()  # 空一行，准备下一次

        except KeyboardInterrupt:
            print()
            return
        except Exception as e:
            emit.log("error", f"  语音循环异常：{e}")
            time.sleep(0.5)


# ================================================================ 常驻守护
#
# 下面这些是「控制台 UI + 输入循环」，依赖 Windows 热键和用户输入，
# 属于入口层职责，所以留在 launcher.py。



def hotkey_worker(apps, books, dry=False, beep_on=True, quiet=False, lock=None):
    """后台热键线程：按住 hold_key 录音 → 识别 → 路由"""
    try:
        import keyboard
    except ImportError:
        log.info("缺少 keyboard 库")
        return

    hold_key = get_env().get("hold_key", "f9")
    exit_key = get_env().get("exit_key", "f12")
    log_path = os.path.join(BASE_DIR, "voice_log.txt")

    while True:
        try:
            while True:
                if keyboard.is_pressed(exit_key):
                    return
                if keyboard.is_pressed(hold_key):
                    break
                time.sleep(0.02)

            if lock is not None:
                if not lock.acquire(timeout=0.3):
                    continue
            try:
                if beep_on:
                    beep("start")
                wav = record_audio_quiet()
                if beep_on:
                    beep("stop")
                if not wav:
                    continue

                text = transcribe(wav)
                try:
                    os.remove(wav)
                except Exception:
                    pass

                if not text:
                    if beep_on:
                        beep("fail")
                    continue

                emit.session(_SID(), "asr", ok=True, text=text)
                emit.log("info", f"\n[语音] 「{text}」")
                result = route_verbose(text, apps, books, dry)
                if beep_on:
                    beep("ok" if result.ok else "fail")
                try:
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(f"[{time.strftime('%H:%M:%S')}] {text} -> {'OK' if result.ok else 'FAIL'}\n")
                except Exception:
                    pass
                print("> ", end="", flush=True)
            finally:
                if lock is not None:
                    lock.release()
        except KeyboardInterrupt:
            return
        except Exception as e:
            if not quiet:
                emit.log("error", f"[热键异常] {e}")
            time.sleep(0.4)


def prelaunch_async():
    """启动时在后台尝试拉起 prelaunch 列表里的应用（失败无所谓）"""
    names = get_env().get("prelaunch") or []
    if not names:
        return

    def _work():
        for nm in names:
            try:
                it, _s = index_find(nm, min_score=90)
                if not it:
                    continue
                target = it.get("real_target") or it["target"]
                if _has_related_process(it["name"], target):
                    continue
                # 只试前 3 种方式，每种短等
                for _mname, fn in LAUNCH_METHODS[:3]:
                    try:
                        fn(target)
                    except Exception:
                        continue
                    t0 = time.time()
                    while time.time() - t0 < 2.5:
                        time.sleep(0.25)
                        if _has_related_process(it["name"], target):
                            break
                    else:
                        continue
                    break
            except Exception:
                continue

    import threading
    threading.Thread(target=_work, daemon=True).start()


def combined_loop(apps, books, dry=False):
    """
    混合模式：既能按 F9 说话，也能在窗口里直接打字输入命令。
    """
    import threading

    hold_key = get_env().get("hold_key", "f9")
    exit_key = get_env().get("exit_key", "f12")

    # 预热模型
    try:
        from faster_whisper import WhisperModel
        if _WHISPER["model"] is None:
            size = get_env().get("whisper_size", "base")
            root = get_env().get("whisper_model_path") or os.path.join(BASE_DIR, "models")
            log.info("  加载识别模型...")
            _WHISPER["model"] = WhisperModel(
                size, device="cpu", compute_type="int8", download_root=root)
    except Exception as e:
        emit.log("warning", f"[警告] 模型加载失败：{e}")

    lock = threading.Lock()
    t = threading.Thread(
        target=hotkey_worker, args=(apps, books, dry, True, False, lock), daemon=True)
    t.start()

    prelaunch_async()

    print()
    print("=" * 64)
    log.info("  语音助手 · 混合模式")
    print(f"  【语音】按住 [{hold_key.upper()}] 说话，松开执行")
    print(f"          说话时按住 [{(get_env().get('minor_key') or 'f10').upper()}] = 少数模式（含 code/installer/archive）")
    print(f"  【打字】直接输入命令后回车，例如：打开b站 / 工作模式 / 剪映")
    if is_elevated():
        log.error("  ⚠ 当前以管理员权限运行：剪映/微信/夸克等应用可能拒绝启动")
        log.info("     建议关闭本窗口，普通双击 voice.bat 启动（不要右键管理员运行）")
    print(f"  list 列表 | env 环境 | exit 退出 | [{exit_key.upper()}] 直接退出")
    print("=" * 64)

    while True:
        try:
            text = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not text:
            continue
        low = text.lower()
        if low in ("exit", "quit", "q", "退出"):
            break
        if low in ("list", "列表"):
            print_list(apps, books)
            continue
        if low in ("env", "check", "环境"):
            check_env()
            continue

        with lock:
            route_verbose(text, apps, books, dry)




def daemon_loop(apps, books, dry=False):
    try:
        import keyboard
    except ImportError:
        log.info("缺少 keyboard 库")
        return

    hold_key = get_env().get("hold_key", "f9")
    exit_key = get_env().get("exit_key", "f12")
    beep_on = get_env().get("beep", True)

    # 预加载模型，避免第一次说话时卡
    try:
        from faster_whisper import WhisperModel
        size = get_env().get("whisper_size", "base")
        root = get_env().get("whisper_model_path") or os.path.join(BASE_DIR, "models")
        if _WHISPER["model"] is None:
            _WHISPER["model"] = WhisperModel(
                size, device="cpu", compute_type="int8", download_root=root)
    except Exception as e:
        emit.log("warning", f"[警告] 模型预加载失败：{e}")

    print("=" * 60)
    log.info("  语音助手已常驻")
    print(f"  按住 [{hold_key.upper()}] 说话，松开自动执行")
    print(f"  说话时按住 [{(get_env().get('minor_key') or 'f10').upper()}] = 少数模式（含 code/installer/archive）")
    print(f"  按 [{exit_key.upper()}] 退出")
    print("=" * 60)
    if beep_on:
        beep("ok")

    prelaunch_async()

    log_path = os.path.join(BASE_DIR, "voice_log.txt")

    while True:
        try:
            # 等按下
            while True:
                if keyboard.is_pressed(exit_key):
                    log.info("\n已退出")
                    if beep_on:
                        beep("stop")
                    return
                if keyboard.is_pressed(hold_key):
                    break
                time.sleep(0.02)

            if beep_on:
                beep("start")

            wav = record_audio_quiet()

            if beep_on:
                beep("stop")

            if not wav:
                continue

            text = transcribe(wav)
            try:
                os.remove(wav)
            except Exception:
                pass

            if not text:
                if beep_on:
                    beep("fail")
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"[{time.strftime('%H:%M:%S')}] <识别失败>\n")
                continue

            emit.session(_SID(), "asr", ok=True, text=text)
            emit.log("info", f"\n[{time.strftime('%H:%M:%S')}] 「{text}」")
            result = route_verbose(text, apps, books, dry)

            if beep_on:
                beep("ok" if result.ok else "fail")

            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%H:%M:%S')}] {text} -> {'OK' if result.ok else 'FAIL'}\n")

        except KeyboardInterrupt:
            log.info("\n已退出")
            return
        except Exception as e:
            emit.log("error", f"[异常] {e}")
            time.sleep(0.5)


# ================================================================ 检查
#
# check_env 是「看环境」的人读输出，print_list / interactive 是控制台 UI。
# 它们依赖 launcher 这一层的运行态（__main__ 入口），所以留在这里。

# ================================================================ 检查

def check_env():
    print("=" * 60)
    print("  环境检查")
    print("=" * 60)

    def line(ok, name, note=""):
        print(f"  {'[OK]' if ok else '[--]'} {name:<22} {note}")

    for mod, note in [("psutil", "进程检测"), ("win32gui", "窗口检测"),
                      ("pycaw", "音量控制"), ("keyboard", "全局热键"),
                      ("sounddevice", "录音"), ("soundfile", "音频写文件"),
                      ("faster_whisper", "语音识别")]:
        try:
            __import__(mod)
            line(True, mod, note)
        except ImportError:
            line(False, mod, note + "  未安装")

    line(os.path.isfile(CONFIG_PATH), "apps.json", CONFIG_PATH)
    line(os.path.isfile(PLAYBOOK_PATH), "playbooks.json", PLAYBOOK_PATH)
    line(os.path.isfile(get_edge_exe()), "Edge", get_edge_exe())
    line(ai_available(), "本地 AI", _AI["backend"] or "未检测到 Ollama / llama-cpp")

    # UI 控制能力
    if engine is not None:
        line(getattr(engine, "UIA_OK", False), "UIA 控件控制", "通用点击/输入")
        line(getattr(engine, "HAS_OCR", False), "OCR 兜底",
             "已启用" if getattr(engine, "HAS_OCR", False) else "需 winsdk（可选）")
    else:
        line(False, "UIA 控件控制", "engine.py 未加载")

    items = load_index()
    if items:
        apps_n = sum(1 for i in items if i.get("kind") == "app")
        dirs_n = sum(1 for i in items if i.get("kind") == "folder")
        line(True, "索引", f"{len(items)} 项（应用 {apps_n} / 文件夹 {dirs_n}）")
    else:
        line(False, "索引", "未建立，运行 launcher.py --reindex")

    # ④ 心跳：助手最近一次成功执行是什么时候，超时即视为失联
    line(HEARTBEAT.is_alive(), "助手在线", HEARTBEAT.describe())

    # ① 上限是数据：报出音量的当前值和只读上限
    vol_value, vol_limit = _get_volume_state()
    line(True, "音量上限", f"{vol_value}/{vol_limit}（上限由执行器侧拥有，控制侧只读）")

    # Tier 1.25：能力表。没初始化过就先建一次，保证 --check 任何时候都有内容。
    if len(CAPS) == 0:
        try:
            _init_capabilities()
        except Exception as e:                      # 配置坏了也不能让 --check 崩
            print(f"  [--] 能力表初始化失败：{e}")
    line(len(CAPS) > 0, "能力表", CAPS.describe())

    print()
    print("  安装缺的：")
    print("    pip install psutil pywin32")
    print("    pip install pycaw comtypes          # 音量")
    print("    pip install keyboard                # 热键")
    print("    pip install sounddevice soundfile   # 录音")
    print("    pip install faster-whisper          # 识别")
    print("=" * 60)


# ================================================================ 界面

def print_list(apps, books):
    print("=" * 70)
    print("  应用（Tier 1）")
    print("=" * 70)
    for n, c in apps.items():
        print(f"  {n:<8} [{c.get('launch', {}).get('type')}] {c.get('launch', {}).get('value', '')}")
    print()
    print("=" * 70)
    print("  剧本（Tier 1.5）")
    print("=" * 70)
    for n, b in books.items():
        print(f"  {n}")
        print(f"    触发：{' / '.join(b.get('triggers', []))}")
        for i, s in enumerate(b.get('steps', []), 1):
            print(f"    {i}. {s.get('action'):<12} {s.get('label', '')}")
    print("=" * 70)


def interactive(apps, books, dry=False):
    print()
    print("=" * 70)
    print("  语音启动器" + ("  [DRY]" if dry else ""))
    print("  试试：打开b站 / 工作模式 / 打开b站 然后 休息模式")
    print("  list 列表 | env 环境检查 | voice 语音 | exit 退出")
    print("=" * 70)

    while True:
        try:
            text = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not text:
            continue
        low = text.lower()
        if low in ("exit", "quit", "q", "退出"):
            break
        if low in ("list", "列表"):
            print_list(apps, books)
            continue
        if low in ("env", "check", "环境"):
            check_env()
            continue
        if low in ("voice", "语音"):
            voice_hotkey_loop(apps, books, dry)
            continue
        route_verbose(text, apps, books, dry)


# ================================================================ 单实例 / 环境


_SINGLE_MUTEX = None      # 必须持有引用，否则 GC 会释放互斥量
_SINGLE_LOCKED = False


def acquire_single_instance(name="DSH_VoiceAssistant_SingleInstance"):
    """
    单实例锁：重复启动会互相抢 F9 热键，导致「一个录音失败」或「重复执行」。

    要点：
      · 用 Global\\ 命名空间，跨会话也能看到对方（Local\\ 只在当前登录会话内有效）
      · CreateMutexW 的 bInitialOwner 传 True，再用 WaitForSingleObject 确认
        —— 只看 GetLastError==183 在某些环境下会误判
      · 互斥量句柄要存到模块全局，函数返回后不能被回收
    返回 (抢到?, handle)
    """
    global _SINGLE_MUTEX, _SINGLE_LOCKED
    if _SINGLE_LOCKED:
        return True, _SINGLE_MUTEX

    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32

        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD

        full_name = "Global\\" + name
        h = k32.CreateMutexW(None, True, full_name)
        err = k32.GetLastError()
        if not h:
            # 创建失败（极少数权限受限环境），退回 Local\ 再试一次，实在不行就放行
            h = k32.CreateMutexW(None, True, name)
            err = k32.GetLastError()
            if not h:
                return True, None

        already = (err == 183)  # ERROR_ALREADY_EXISTS
        WAIT_OBJECT_0 = 0
        WAIT_ABANDONED = 0x80
        WAIT_TIMEOUT = 0x102

        rc = k32.WaitForSingleObject(h, 0)
        if already and rc == WAIT_TIMEOUT:
            # 别人正持有 → 冲突
            k32.CloseHandle(h)
            return False, None
        if rc in (WAIT_OBJECT_0, WAIT_ABANDONED):
            _SINGLE_MUTEX = h
            _SINGLE_LOCKED = True
            return True, h
        # 其它状态视为可用
        _SINGLE_MUTEX = h
        _SINGLE_LOCKED = True
        return True, h
    except Exception:
        return True, None


def is_elevated():
    """当前是否以管理员身份运行（会影响部分应用的启动）"""
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def normalize_temp_env():
    """
    修正 TEMP/TMP：DSH 环境里给的是 8.3 短路径（如 C:\\Users\\ADMINI~1\\...），
    Electron 类应用（剪映、夸克等）会因此报「%temp% 无写入权限」并崩溃。
    这里统一改成完整长路径。
    """
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    long_temp = os.path.join(home, r"AppData\Local\Temp")
    if not os.path.isdir(long_temp):
        return False
    changed = False
    for k in ("TEMP", "TMP"):
        cur = os.environ.get(k, "")
        if "~" in cur or os.path.normcase(cur) != os.path.normcase(long_temp):
            os.environ[k] = long_temp
            changed = True
    return changed


def main():
    normalize_temp_env()
    if not os.path.isfile(CONFIG_PATH):
        print(f"找不到 {CONFIG_PATH}")
        return

    # 启动即初始化能力表（Tier 1.25 的数据源）。放在解析参数之前，
    # 这样 --check / --list / 交互 / 语音所有入口拿到的都是同一份能力表。
    try:
        _init_capabilities(load_apps())
    except Exception as e:
        # 能力表坏了不能连带把启动器拖死：降级成空表，Tier 1.25 自然不命中，
        # 其它 Tier（应用/剧本/索引/AI）全部照旧可用。
        print(f"  [能力表] 初始化失败，本次降级运行：{e}")

    args = sys.argv[1:]
    # --minor：强制本次指令按「少数模式」匹配（等价于说话时按住 F10），
    # 方便文字通道 / 无键盘环境验证「打开 main.py」这类 code 文件。
    force_minor = "--minor" in args
    if force_minor:
        args = [x for x in args if x != "--minor"]
    # 只有常驻/语音模式需要单实例保护
    if not args or args[0] in ("--both", "--daemon", "--voice"):
        ok, _h = acquire_single_instance()
        if not ok:
            log.info("已有一个语音助手在运行（请先关掉那个窗口，或按 F12 退出）")
            try:
                input("按回车关闭本窗口...")
            except Exception:
                pass
            return

    apps = load_apps()
    books = load_playbooks()

    dry = False
    if args and args[0] == "--dry":
        dry = True
        args = args[1:]
    use_ai = True
    if args and args[0] == "--noai":
        use_ai = False
        args = args[1:]

    # 日志初始化放在参数解析之后、任何业务逻辑之前：
    #   · --check / --list 这些"看输出"的子命令保持纯 print，不受日志级别影响
    #   · 之后的交互/语音/单次执行全部走日志，控制台格式与原来逐字一致
    setup_logging(level="INFO", log_dir=os.path.join(BASE_DIR, "logs"), console=True)

    if not args:
        interactive(apps, books, dry)
        return
    if args[0] == "--list":
        print_list(apps, books)
        return
    if args[0] == "--ui":
        # 桌面窗口（pywebview）。依赖缺失时 voicecore.ui 内部会降级为浏览器打开。
        from voicecore.ui import run_ui
        run_ui()
        return
    if args[0] == "--reindex":
        try:
            import indexer
            indexer.build_index()
            load_index(force=True)
        except Exception as e:
            print(f"重建索引失败：{e}")
        return
    if args[0] == "--find":
        kw = " ".join(args[1:])
        it, s = index_find(kw, minor=force_minor)
        if it:
            loc = it.get("target") or it.get("path") or ""
            print(f"命中：{it['name']} ({it.get('kind')}, {s}) -> {loc}")
        else:
            print(f"索引里没有「{kw}」")
        return
    if args[0] == "--check":
        check_env()
        return
    if args[0] == "--voice":
        voice_hotkey_loop(apps, books, dry)
        return
    if args[0] == "--both":
        combined_loop(apps, books, dry)
        return
    if args[0] == "--daemon":
        daemon_loop(apps, books, dry)
        return
    if args[0] == "--text":
        # 文字输入：跳过语音识别，直接把这句话交给路由。
        #
        # 这是「文字通道」正式化 —— 以前只有把中文当位置参数传才凑巧能用
        #（`launcher.py 打开记事本`），那是副作用，不是设计。
        # 现在改成显式参数，方便批处理、其它程序、脚本调用：
        #     launcher.py --text "打开记事本"
        #     launcher.py --text "搜B站 周杰伦"
        #     launcher.py --dry --noai --text "音量调到70"
        text = " ".join(args[1:]).strip()
        if not text:
            print('--text 后面要跟要执行的指令，例如：')
            print('    launcher.py --text "打开记事本"')
            print('    launcher.py --text "搜B站 周杰伦"')
            return
        if force_minor:
            try:
                from voicecore import minor_mode
                minor_mode.mark_minor(True)
            except Exception:
                pass
        result = route_verbose(text, apps, books, dry, use_ai)
        if not result.ok:
            sys.exit(1)
        return

    if force_minor:
        try:
            from voicecore import minor_mode
            minor_mode.mark_minor(True)
        except Exception:
            pass
    result = route_verbose(" ".join(args), apps, books, dry, use_ai)
    if not result.ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
