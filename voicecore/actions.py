# -*- coding: utf-8 -*-
"""voicecore.actions —— 所有「真的动手」的动作 + 底层启动/窗口/进程工具
  act_open_url / act_open_app / act_kill / act_focus
  act_set_volume / act_volume                       （音量）
  act_notify / act_wait                             （通知、等待）
  act_click / act_input / act_key / act_wait_for /
  act_ocr_click / act_uia_dump / act_input_focused  （UIA 自动化）
  act_open_index                                    （按索引打开）
  launch_and_wait / LAUNCH_METHODS / _open_folder 等
  emergency_stop                                    （双层急停）
音量状态 _volume_state 是本模块的模块级变量：act_set_volume 和
emergency_stop 都写它。capabilities / router 通过 `actions._volume_state`
读它（见那两个模块顶部的「跨模块显式绑定」）。"""

import os
import re
import time
import threading
import subprocess

from voicecore import config
from voicecore import fileindex as FI
from voicecore.config import engine  # noqa: F401
from voicecore.event_bus import emit

# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
from voicecore.capabilities import _emit_maker
from voicecore.config import fill, get_edge_exe
from voicecore.matching import index_find
from voicecore.safety import _ABORT
# ================================================================ 窗口 / 进程

def find_windows(keyword):
    """按标题找窗口，返回 [(标题, hwnd), ...]

    排序规则：完全相同的标题排最前，其次标题最短的。
    这样「爱奇艺」不会先匹配到「爱奇艺-Shadow」这类影子窗口。
    """
    try:
        import win32gui
    except ImportError:
        return []

    kw = keyword.lower()
    found = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            t = win32gui.GetWindowText(hwnd)
            if t and kw in t.lower():
                found.append((t, hwnd))
        return True

    win32gui.EnumWindows(cb, None)
    found.sort(key=lambda x: (0 if x[0].strip().lower() == kw else 1, len(x[0])))
    return found


def focus_window(hwnd):
    try:
        import win32gui
        import win32con
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def process_running(name):
    try:
        import psutil
    except ImportError:
        return False
    name = name.lower()
    for p in psutil.process_iter(['name']):
        try:
            if (p.info['name'] or '').lower() == name:
                return True
        except Exception:
            continue
    return False


def wait_window(keyword, timeout=8):
    """等窗口出现，返回 hwnd 或 None"""
    end = time.time() + timeout
    while time.time() < end:
        wins = find_windows(keyword)
        if wins:
            return wins[0][1]
        time.sleep(0.2)
    return None


# ================================================================ 启动应用

def _version_key(text):
    """把 '14.10.0.10318' 转成可比较的元组"""
    nums = re.findall(r"\d+", text or "")
    return tuple(int(x) for x in nums) if nums else (0,)


def _resolve_exe(value):
    """解析 exe 路径。支持通配符，多命中时取版本号最大的。

    这样客户端升级换了目录（如 iqiyi\\LStyle\\<版本>\\QyClient.exe）配置不用改。
    """
    value = os.path.expandvars(value)
    if "*" not in value and "?" not in value:
        return value if os.path.isfile(value) else ""
    import glob as _glob
    hits = [p for p in _glob.glob(value) if os.path.isfile(p)]
    if not hits:
        return ""
    if len(hits) == 1:
        return hits[0]

    def _key(p):
        parent = os.path.basename(os.path.dirname(p))
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            mtime = 0
        return (_version_key(parent), mtime)

    return max(hits, key=_key)


def _launch_specs(cfg):
    """主 launch 加 fallback，按优先级返回候选列表"""
    out = []
    primary = cfg.get("launch") or {}
    if primary:
        out.append(primary)
    for fb in (cfg.get("fallback") or []):
        if fb:
            out.append(fb)
    return out


def _do_launch(ltype, value):
    """执行一次启动动作。失败抛异常，由上层决定是否换下一个候选。"""
    if ltype == "url":
        subprocess.Popen(f'"{get_edge_exe()}" "{value}"', shell=True)
    elif ltype == "uri":
        subprocess.Popen(f'start "" "{value}"', shell=True)
    elif ltype in ("exe", "lnk"):
        real = _resolve_exe(value)
        if not real:
            raise FileNotFoundError(f"找不到 {value}")
        try:
            os.startfile(real)
        except Exception:
            subprocess.Popen([real], cwd=os.path.dirname(real) or None)
    elif ltype == "shell":
        subprocess.Popen(value, shell=True)
    else:
        raise ValueError(f"未知 launch.type：{ltype}")


def _wait_process(name, timeout):
    """等到指定进程出现"""
    deadline = time.time() + max(timeout, 0.1)
    while time.time() < deadline:
        if process_running(name):
            return True
        time.sleep(0.2)
    return False


def launch_and_wait(app_name, cfg, dry=False):
    """启动应用。

    支持多候选：主 launch 失败时依次尝试 fallback（例如本地客户端 → 网页）。
    判定成功的条件按顺序：
      1. 已经有匹配标题的可见窗口 → 激活，直接返回
      2. 启动后等到匹配标题的可见窗口
      3. 启动后等到指定进程（适用于只在托盘、标题对不上的客户端）
      4. 候选里没有要求任何等待 → 发命令即算成功
    """
    specs = _launch_specs(cfg)
    timeout = cfg.get("timeout", config.get_env().get("默认超时秒", 8))
    title = cfg.get("window_title") or ""
    proc = cfg.get("process") or ""

    if dry:
        desc = " → ".join(
            f"{s.get('type')}:{s.get('value', '')}" for s in specs) or "（空）"
        return True, f"[dry] 启动 {app_name} ({desc})"

    # 1. 已有可见窗口 → 直接激活
    if title:
        wins = find_windows(title)
        if wins and focus_window(wins[0][1]):
            return True, f"{app_name} 已在运行，已激活窗口"

    errors = []
    for spec in specs:
        ltype = spec.get("type")
        value = spec.get("value", "")
        s_title = spec.get("window_title", title)
        s_proc = spec.get("process", proc)
        s_timeout = spec.get("timeout", timeout)

        try:
            _do_launch(ltype, value)
        except Exception as e:
            errors.append(f"{ltype}={e}")
            continue

        # 网页类不等窗口，发命令即算成功
        if ltype == "url":
            return True, f"{app_name} 已打开网页（{value}）"

        # 2. 等窗口
        if s_title:
            hwnd = wait_window(s_title, s_timeout)
            if hwnd:
                focus_window(hwnd)
                return True, f"{app_name} 已启动（{ltype}）"
            # 窗口没等到，但进程起来了：托盘型客户端，算成功，不要退回网页
            if s_proc and process_running(s_proc):
                return True, f"{app_name} 已启动（{ltype}，窗口在托盘里）"
            errors.append(f"{ltype} 未等到窗口")
            continue

        # 3. 等进程
        if s_proc:
            if _wait_process(s_proc, s_timeout):
                return True, f"{app_name} 已启动（{ltype}）"
            errors.append(f"{ltype} 未等到进程 {s_proc}")
            continue

        # 4. 不等待
        return True, f"{app_name} 已发出启动命令（{ltype}）"

    return False, f"{app_name} 启动失败（{'；'.join(errors) or '无候选'}）"


def act_open_url(url, params, dry=False):
    url = fill(url, params)
    if dry:
        return True, f"[dry] 打开 {url}"
    try:
        subprocess.Popen(f'"{get_edge_exe()}" "{url}"', shell=True)
        return True, f"已打开 {url}"
    except Exception as e:
        return False, f"打开失败：{e}"


def act_open_app(app_name, apps, params, dry=False):
    app_name = fill(app_name, params)
    if app_name not in apps:
        return False, f"未配置的应用：{app_name}"
    return launch_and_wait(app_name, apps[app_name], dry)


def act_kill(proc_name, dry=False):
    if dry:
        return True, f"[dry] 结束进程 {proc_name}"
    try:
        import psutil
    except ImportError:
        return False, "缺少 psutil"
    killed = 0
    for p in psutil.process_iter(['name']):
        try:
            if (p.info['name'] or '').lower() == proc_name.lower():
                p.kill()
                killed += 1
        except Exception:
            continue
    if killed:
        return True, f"已结束 {killed} 个 {proc_name}"
    return True, f"{proc_name} 本来就没在跑"


def act_focus(app_name, apps, params, dry=False):
    """激活已打开的窗口，不开新的"""
    name = fill(app_name, params)
    if name not in apps:
        return False, f"未配置的应用：{name}"
    title = apps[name].get("window_title", "")
    if dry:
        return True, f"[dry] 激活 {name}"
    if not title:
        return False, f"{name} 没有配置 window_title，无法激活"
    wins = find_windows(title)
    if wins and focus_window(wins[0][1]):
        return True, f"已激活 {name}"
    return False, f"{name} 没有打开的窗口"



# ================================================================ 音量

# 音量状态归本模块所有：act_set_volume 和 emergency_stop 都写它，
# capabilities / router 读的时候走 `actions._volume_state`。
from voicecore.capabilities import ScalarLevel    # noqa: E402
from voicecore.safety import SAFE_VOLUME           # noqa: E402

# 音量控制器：执行器侧（本进程）拥有 limit，控制侧只能通过 apply 操作。
# _volume_state.value 始终表示「真实音量」，dry 与真实执行都会更新它。
_volume_state = ScalarLevel("音量", SAFE_VOLUME, limit=100, min_value=0)


def _get_volume_state():
    """给外部（测试 / GUI / --check）读当前音量与上限。返回 (value, limit)。"""
    return _volume_state.value, _volume_state.limit


def _volume_candidates():
    """
    依次产出可用的音量接口对象。
    兼容 pycaw 新旧 API：新版 GetSpeakers() 返回 AudioDevice，旧版返回 IMMDevice。
    """
    from ctypes import cast, POINTER
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    dev = AudioUtilities.GetSpeakers()

    # 新 API：dev 自己就有 EndpointVolume，或带 Activate
    for attr in ("EndpointVolume", "SimpleAudioVolume"):
        obj = getattr(dev, attr, None)
        if obj is not None and attr == "EndpointVolume":
            yield obj
            return

    if hasattr(dev, "Activate"):
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        yield cast(iface, POINTER(IAudioEndpointVolume))
        return

    # 最老的写法：直接传 dev
    try:
        yield cast(dev, POINTER(IAudioEndpointVolume))
    except Exception:
        pass


def act_set_volume(value, dry=False, op="set"):
    """调音量。三分法：op = "set" / "increase" / "decrease"。

    · op="set"（默认）→ 设为绝对值，**行为与旧版完全一致**
      act_set_volume(50) 等价于 act_set_volume(50, op="set")。
    · op="increase" → 在当前音量基础上 +value
    · op="decrease" → 在当前音量基础上 -value

    所有结果都会被 ScalarLevel 截断到 [min_value, limit]，上限不可越。
    返回值仍然是 (bool, str)，消息格式沿用旧的「音量已设为 N」。
    """
    is_relative = (op or "set").strip().lower() not in ("set", "set_to", "abs")
    op_key = (op or "set").strip().lower()
    amount = None
    old_value = _volume_state.value

    # ---- 相对量：基于当前真实音量算出目标绝对值 ----
    if is_relative:
        try:
            amount = abs(int(float(value)))
        except (TypeError, ValueError):
            return False, f"音量变化量不合法：{value!r}"
        value = _volume_state.can(op, amount)   # 已被 clamp 到 [min, limit]

    # ---- dry：只动逻辑状态，不碰硬件 ----
    if dry:
        _volume_state.value = value
        if is_relative:
            return True, (f"[dry] 音量 {old_value} → {value}"
                          f"（{op_key} {amount}，上限 {_volume_state.limit}）")
        return True, f"[dry] 音量设为 {value}"

    try:
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # noqa
    except ImportError:
        return False, "缺少 pycaw（pip install pycaw comtypes）"

    target = max(0.0, min(1.0, float(value) / 100.0))
    last_err = None

    # 方案 A：pycaw 接口
    try:
        for vol in _volume_candidates():
            vol.SetMasterVolumeLevelScalar(target, None)
            _volume_state.value = int(round(target * 100))
            return True, f"音量已设为 {value}"
    except Exception as e:
        last_err = e

    # 方案 B：直接调 Win32 Core Audio（不依赖 pycaw 版本）
    try:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL, CoCreateInstance
        from pycaw.pycaw import IMMDeviceEnumerator, IAudioEndpointVolume
        from pycaw.constants import CLSID_MMDeviceEnumerator, EDataFlow, ERole

        enumerator = CoCreateInstance(
            CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, CLSCTX_ALL)
        device = enumerator.GetDefaultAudioEndpoint(EDataFlow.eRender.value, ERole.eMultimedia.value)
        iface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        vol = cast(iface, POINTER(IAudioEndpointVolume))
        vol.SetMasterVolumeLevelScalar(target, None)
        _volume_state.value = int(round(target * 100))
        return True, f"音量已设为 {value}"
    except Exception as e:
        last_err = e

    # 方案 C：老式内置接口
    try:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        device = AudioUtilities.GetSpeakers()
        interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        vol = cast(interface, POINTER(IAudioEndpointVolume))
        vol.SetMasterVolumeLevelScalar(target, None)
        _volume_state.value = int(round(target * 100))
        return True, f"音量已设为 {value}"
    except Exception as e:
        last_err = e

    # 方案 D：nircmd 兜底
    nircmd = os.path.join(config.BASE_DIR, "nircmd.exe")
    if os.path.isfile(nircmd):
        try:
            subprocess.run([nircmd, "setsysvolume", str(int(target * 65535))],
                           check=True, capture_output=True)
            _volume_state.value = int(round(target * 100))
            return True, f"音量已设为 {value}（nircmd）"
        except Exception as e:
            last_err = e

    return False, f"调音量失败：{last_err}"


def act_volume(step, params, dry=False):
    """剧本用的调音量动作：支持 op / value / delta / default_step。

    playbooks.json 里可以写：
      {"action": "set_volume", "value": 50}                    # 老的绝对值写法
      {"action": "set_volume", "op": "increase", "value": 10}  # 大一点
      {"action": "set_volume", "op": "decrease"}               # 小一点（默认一步）
      {"action": "set_volume", "op": "increase",
       "value": "{step}", "default_step": 10}                  # 可选步长

    关于 default_step：触发词里的 {step} 是可选槽位。
    用户说「音量调大」时 params 里没有 step，value 会保持字面量 "{step}"，
    这时必须退回 default_step（默认 10），否则会被当成 0，
    变成「调了等于没调」——这是很难发现的静默 bug。
    """
    op = fill(str(step.get("op", "set")), params).strip().lower()
    raw = step.get("value", step.get("delta"))

    is_relative = op.startswith(("inc", "dec")) or op in ("up", "down")
    if raw is None:
        value = 0 if is_relative else SAFE_VOLUME
    else:
        filled = fill(str(raw), params).strip()
        # 形如 "{step}" 没被替换（用户没给步长）→ 用 default_step
        if not filled or re.fullmatch(r"\{[^}]*\}", filled):
            value = step.get("default_step", 10)
        else:
            value = filled

    ok, msg = act_set_volume(value, dry, op=op)
    if not ok and "未知操作" not in msg:
        # 执行失败时说明当前逻辑值没变（真实音量很可能也没变）
        msg += f"（逻辑音量仍为 {_volume_state.value}）"
    return ok, msg


# ================================================================ 急停

def emergency_stop(emit=None, dry=False):
    """双层急停。抄郊狼的「clear」+「set 0」两层，缺一层都停不干净。

    第一层：置取消标志 → run_playbook 每执行一步前检查，在途命令立即中止。
    第二层：状态归零   → 音量回 SAFE_VOLUME（默认 50），并把逻辑状态同步回去。

    除了 op 之外还做两件事：
      · 把标志复位，让下一条命令能正常执行（急停不是永久停机）。
      · 静默失败：急停本身绝不能因为调音量失败而抛异常。
      · dry=True 时只走逻辑层，不碰真实硬件（测试和 --dry 用）。

    返回 (ok, msg)；emit 不为 None 时把过程发出去。
    """
    out = _emit_maker(emit)

    # 第一层：取消在途命令
    _ABORT["flag"] = True
    out("  [急停 1/2] 已取消在途命令")

    # 第二层：状态归零（先复位标志，避免归零动作自己撞上取消标志）
    _ABORT["flag"] = False
    if dry:
        _volume_state.value = SAFE_VOLUME
        out(f"  [急停 2/2] [dry] 音量归零到 {SAFE_VOLUME}")
        return True, f"已停止（dry）。音量归零到 {SAFE_VOLUME}（上限 {_volume_state.limit}）"

    ok, msg = act_set_volume(SAFE_VOLUME, op="set")
    if ok:
        out(f"  [急停 2/2] {msg}")
        return True, f"已停止。{msg}"
    # 归零失败也要把逻辑音量拉回安全值，保证「状态归零」这层不失效
    _volume_state.value = SAFE_VOLUME
    out(f"  [急停 2/2] 硬件归零失败，逻辑音量已强制回到 {SAFE_VOLUME}：{msg}")
    return False, f"已停止，但音量归零失败：{msg}"


# ================================================================ 其它动作

def act_notify(text, dry=False):
    text = str(text)
    if dry:
        return True, f"[dry] 提示：{text}"
    emit.log("info", f"    >> {text}")
    return True, "已提示"


def act_wait(seconds, dry=False):
    if dry:
        return True, f"[dry] 等待 {seconds}s"
    time.sleep(float(seconds))
    return True, f"已等待 {seconds}s"


# ---------------------------------------------------------------- UI 控制动作
# 通用：不针对具体软件，按“文字”找控件

def _resolve_window(window, dry=False):
    """把窗口名解析成 hwnd；空则用前台窗口"""
    if not window:
        h, t = engine.foreground()
        return h, t or "前台窗口"
    h, t = engine.find_window(window)
    return h, t


def act_click(step, params, dry=False):
    target = fill(step.get("target", ""), params)
    window = fill(step.get("window", ""), params)
    ctype = step.get("ctype")
    if dry:
        return True, f"[dry] 点击「{target}」in {window or '前台'}"
    h, t = _resolve_window(window)
    if not h and window:
        return False, f"找不到窗口：{window}"
    ok, msg = engine.click(hwnd=h, text=target, ctype=ctype)
    return ok, f"{msg} [{t}]"


def act_input(step, params, dry=False):
    target = fill(step.get("target", ""), params)
    value = fill(step.get("text", ""), params)
    window = fill(step.get("window", ""), params)
    clear = step.get("clear", True)
    if dry:
        return True, f"[dry] 在「{target}」输入 {value!r}"
    h, t = _resolve_window(window)
    if not h and window:
        return False, f"找不到窗口：{window}"
    ok, msg = engine.set_value(hwnd=h, text=target, value=value, clear=clear)
    return ok, f"{msg} [{t}]"


def act_key(step, params, dry=False):
    keys = fill(step.get("keys", ""), params)
    window = fill(step.get("window", ""), params)
    if dry:
        return True, f"[dry] 发送按键 {keys}"
    h, t = _resolve_window(window)
    ok, msg = engine.send_keys(keys, hwnd=h)
    return ok, f"{msg} [{t}]"


def act_wait_for(step, params, dry=False):
    target = fill(step.get("target", ""), params)
    window = fill(step.get("window", ""), params)
    timeout = float(step.get("timeout", 5))
    if dry:
        return True, f"[dry] 等待「{target}」出现"
    h, t = _resolve_window(window)
    ok, msg = engine.wait_for_text(target, hwnd=h, timeout=timeout)
    return ok, f"{msg} [{t}]"


def act_ocr_click(step, params, dry=False):
    target = fill(step.get("target", ""), params)
    window = fill(step.get("window", ""), params)
    if dry:
        return True, f"[dry] OCR 点击「{target}」"
    if not engine.HAS_OCR:
        return False, "OCR 不可用（需 winsdk）"
    h, t = _resolve_window(window)
    if not h:
        return False, f"找不到窗口：{window}"
    ok, msg = engine.ocr_click(h, target)
    return ok, f"{msg} [{t}]"


def act_uia_dump(step, params, dry=False):
    window = fill(step.get("window", ""), params)
    h, t = _resolve_window(window)
    if not h:
        return False, f"找不到窗口：{window}"
    engine.dump(h, t or "")
    return True, f"已打印 {t} 的控件树"


def act_input_focused(step, params, dry=False):
    """往当前焦点输入框写文字（语音听写）"""
    value = fill(step.get("text", ""), params)
    if not value:
        return False, "没有要输入的内容"
    if dry:
        return True, f"[dry] 输入到焦点: {value}"
    ok, msg = engine.set_focused_value(value)
    return ok, msg


# ================================================================ 窗口/进程探测工具

def _win_titles():
    """当前所有可见窗口标题集合（用于判断是否真的启动了）"""
    try:
        import win32gui
        out = set()

        def cb(h, _):
            if win32gui.IsWindowVisible(h):
                t = win32gui.GetWindowText(h)
                if t and t.strip():
                    out.add(t.strip())
            return True

        win32gui.EnumWindows(cb, None)
        return out
    except Exception:
        return set()


def _proc_set():
    """返回 {(进程名, exe小写路径)}"""
    try:
        import psutil
        out = set()
        for p in psutil.process_iter(['name', 'exe']):
            try:
                out.add(((p.info.get('name') or ""),
                         (p.info.get('exe') or "").lower()))
            except Exception:
                continue
        return out
    except Exception:
        return set()


def ps_start(target):
    """
    用 PowerShell Start-Process 启动（等价于双击图标，走 ShellExecute）。
    关键：路径写进临时 .ps1 文件，避免中文经过命令行参数被编码破坏。
    """
    import tempfile
    ps1 = os.path.join(tempfile.gettempdir(), "_dsh_launch.ps1")
    safe = target.replace('"', '""')
    with open(ps1, "w", encoding="utf-8-sig") as f:
        f.write(f'Start-Process -FilePath "{safe}"\n')
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-WindowStyle", "Hidden", "-File", ps1],
        capture_output=True, timeout=25)
    try:
        os.remove(ps1)
    except Exception:
        pass
    return r.returncode == 0


def task_start(target):
    """
    用「计划任务 + 交互式令牌」启动：由 Windows 自己拉起，
    等价于用户登录会话里双击图标。适合拒绝被普通子进程启动的应用。
    """
    import tempfile
    name = "DSH_QuickLaunch"
    bat = os.path.join(tempfile.gettempdir(), "_dsh_launch.bat")
    with open(bat, "w", encoding="gbk", errors="replace") as f:
        f.write("@echo off\r\n")
        f.write(f'start "" "{target}"\r\n')
    try:
        subprocess.run(["schtasks", "/create", "/tn", name, "/tr", bat,
                        "/sc", "once", "/st", "23:59", "/f", "/it",
                        "/rl", "LIMITED"], capture_output=True, timeout=20)
        subprocess.run(["schtasks", "/run", "/tn", name],
                       capture_output=True, timeout=20)
        return True
    except Exception:
        return False
    finally:
        def _cleanup():
            time.sleep(3)
            try:
                subprocess.run(["schtasks", "/delete", "/tn", name, "/f"],
                               capture_output=True, timeout=15)
            except Exception:
                pass
        import threading
        threading.Thread(target=_cleanup, daemon=True).start()


def explorer_start(target):
    """
    通过 explorer.exe 启动目标。
    重要：explorer.exe 运行在普通权限下，由它拉起的目标会「降权」，
    避免从管理员进程直接启动导致应用报「无权限」。
    """
    subprocess.Popen(["explorer.exe", target])


def _related(a, b):
    """两个名字是否相关（互相包含，忽略大小写）"""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if not a or not b:
        return False
    return a in b or b in a


def _win_map():
    """{hwnd: 标题}（按句柄，避免同标题窗口被去重合并）"""
    out = {}
    try:
        import win32gui

        def cb(h, _):
            if win32gui.IsWindowVisible(h):
                t = win32gui.GetWindowText(h)
                if t and t.strip():
                    out[int(h)] = t.strip()
            return True

        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return out


# 启动辅助操作产生的窗口，不算"应用启动成功"
_IGNORE_CLASSES = {"CabinetWClass", "ExploreWClass", "ConsoleWindowClass",
                   "Shell_TrayWnd", "Progman", "WorkerW"}


def _proc_cmdline_has(fragment):
    """是否有进程的命令行包含某片段（能识别 java/javaw 这类包装器）"""
    if not fragment:
        return False
    frag = fragment.lower()
    try:
        import psutil
        for p in psutil.process_iter(['cmdline']):
            try:
                cl = " ".join(p.info.get('cmdline') or []).lower()
                if cl and frag in cl:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _still_alive(hint, target="", window_title=None):
    """复查：应用是否还活着（窗口还在，或相关进程还在）"""
    try:
        base = os.path.splitext(os.path.basename(target))[0] if target else ""
        hints = [h for h in (hint, base) if h]
        now = _win_map()          # {hwnd: 标题}
        for t in now.values():
            if window_title and t == window_title:
                return True
            for h in hints:
                if _related(h, t):
                    return True
        if base and len(base) >= 3 and _proc_cmdline_has(base):
            return True
        # 目标附近目录的进程
        tdir = os.path.dirname(target).lower() if target else ""
        if tdir:
            import psutil
            for p in psutil.process_iter(['exe']):
                try:
                    e = (p.info.get('exe') or '').lower()
                    if e and e.startswith(tdir):
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


_BAD_WINDOW_PAT = ("无权限", "权限提示", "错误", "失败", "已停止工作", "崩溃",
                   "error", "failed", "exception", "crash")


def _is_bad_window(title):
    t = (title or "").lower()
    return any(p in t for p in _BAD_WINDOW_PAT)


def _has_related_process(hint, target=""):
    """是否已有进程在跑（进程名或所在目录与目标相关）"""
    base = os.path.splitext(os.path.basename(target))[0] if target else ""
    tdir = os.path.dirname(target).lower() if target else ""
    hints = [h for h in (hint, base) if h]
    try:
        import psutil
        for p in psutil.process_iter(['name', 'exe']):
            try:
                n = (p.info.get('name') or "")
                e = (p.info.get('exe') or "").lower()
            except Exception:
                continue
            pn = os.path.splitext(n)[0]
            for h in hints:
                if _related(h, pn):
                    return True
            if tdir and e and e.startswith(tdir):
                return True
        if base and len(base) >= 3 and _proc_cmdline_has(base):
            return True
    except Exception:
        pass
    return False


def _wait_main_window(target, hint, timeout=10.0):
    """
    轮询目标进程的 MainWindowHandle，直到出现主窗口。
    比标题匹配可靠（很多应用标题和名字完全不同）。
    返回 (是否有窗口, 窗口标题)
    """
    import psutil
    base = os.path.splitext(os.path.basename(target))[0] if target else ""
    tdir = os.path.dirname(target).lower() if target else ""
    hints = [h for h in (hint, base) if h]
    end = time.time() + timeout
    while time.time() < end:
        try:
            for p in psutil.process_iter(['name', 'exe', 'pid']):
                try:
                    n = p.info.get('name') or ""
                    e = (p.info.get('exe') or "").lower()
                except Exception:
                    continue
                pn = os.path.splitext(n)[0]
                rel = any(_related(h, pn) for h in hints)
                in_dir = bool(tdir and e and e.startswith(tdir))
                if not (rel or in_dir):
                    continue
                pr = psutil.Process(p.info['pid'])
                hwnd = _main_hwnd(pr)
                if hwnd:
                    try:
                        import win32gui
                        t = win32gui.GetWindowText(hwnd)
                    except Exception:
                        t = n
                    if not _is_bad_window(t):
                        return True, t
        except Exception:
            pass
        time.sleep(0.25)
    return False, ""


def _main_hwnd(proc):
    try:
        return proc.windows()[0].handle if proc.windows() else 0
    except Exception:
        return 0


def _find_evidence(before_w, before_p, hint, target=""):
    """
    返回 (证据类型, 说明)：
      ("window", 标题)  —— 看到窗口：最强证据
      ("process", 名称) —— 只有进程：可能加载中，也可能随后崩溃
      (None, "")        —— 无任何证据
    """
    base = os.path.splitext(os.path.basename(target))[0] if target else ""
    hints = [h for h in (hint, base, hint.replace("-", "") if hint else "") if h]
    tdir0 = os.path.dirname(target).lower() if target else ""

    try:
        import win32process
        import psutil

        now = _win_map()          # {hwnd: 标题}
        for hwnd, title in now.items():
            if hwnd in before_w:  # 已存在（按句柄判断，同标题新窗口也能识别）
                continue
            if _is_bad_window(title):
                continue          # 报错/无权限窗口不算成功
            for h in hints:
                if _related(h, title):
                    return "window", title
            # 标题对不上：看窗口属于哪个进程，进程在目标目录下也算
            if tdir0:
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    exe = (psutil.Process(pid).exe() or "").lower()
                    if exe.startswith(tdir0):
                        return "window", title
                except Exception:
                    pass
    except Exception:
        pass

    tdir = os.path.dirname(target).lower() if target else ""

    try:
        for name, exe in (_proc_set() - before_p):
            pn = os.path.splitext(name)[0]
            for h in hints:
                if _related(h, pn):
                    return "process", name
            if tdir and exe and exe.startswith(tdir):
                return "process", name
    except Exception:
        pass

    try:
        if base and len(base) >= 3 and _proc_cmdline_has(base):
            return "process", base
    except Exception:
        pass

    return None, ""


def _changed_for(before_w, before_p, hint, target=""):
    kind, _detail = _find_evidence(before_w, before_p, hint, target)
    return kind is not None


def _changed(before_w, before_p):
    if before_w is not None and (_win_titles() - before_w):
        return True
    if before_p is not None and (_proc_set() - before_p):
        return True
    return False


def _m_startfile(t):
    os.startfile(t)


def _m_popen(t):
    subprocess.Popen([t], cwd=os.path.dirname(t) or None)


def _m_explorer(t):
    subprocess.Popen(["explorer.exe", t])


def _m_explorer_q(t):
    subprocess.Popen(["explorer.exe", '"%s"' % t])


def _m_shellexec(t):
    import ctypes
    ctypes.windll.shell32.ShellExecuteW(None, "open", t, None,
                                        os.path.dirname(t) or None, 1)


def _m_cmdstart(t):
    subprocess.Popen('start "" "%s"' % t, shell=True,
                     cwd=os.path.dirname(t) or None)


def _m_task(t):
    task_start(t)


# 启动方式候选（按"最像双击"→"最不像"排序），逐个试，成功即停
LAUNCH_METHODS = [
    ("explorer", _m_explorer),
    ("startfile", _m_startfile),
    ("ps1", lambda t: ps_start(t)),
    ("popen", _m_popen),
    ("shell-exec", _m_shellexec),
    ("cmd-start", _m_cmdstart),
    ("explorer-quoted", _m_explorer_q),
    ("计划任务", _m_task),
]


def _is_activate_only(name, target=""):
    """该应用是否被标记为「只激活、不启动」"""
    lst = config.get_env().get("activate_only") or []
    if not lst:
        return False
    base = os.path.splitext(os.path.basename(target))[0] if target else ""
    cands = [n.strip().lower() for n in (name, base) if n]
    for item in lst:
        it = str(item).strip().lower()
        if not it:
            continue
        for c in cands:
            if it == c or it in c or c in it:
                return True
    return False


def _tray_activate(name, bw=None, bp=None):
    """点托盘图标把应用唤出来"""
    if engine is None:
        return False, "引擎未加载"
    try:
        ok, msg = engine.tray_click(name)
    except Exception as e:
        return False, f"托盘点击失败：{e}"
    if not ok:
        return False, msg

    # 点完等窗口出现
    if bw is None:
        bw = _win_map()
    t0 = time.time()
    while time.time() - t0 < 6.0:
        time.sleep(0.3)
        now = _win_map()
        for hwnd, t in now.items():
            if hwnd in bw or _is_bad_window(t):
                continue
            return True, f"已从托盘唤出「{name}」→ {t}"
        # 也检查是否已有相关窗口标题
        for t in now.values():
            if _related(name, t):
                return True, f"「{name}」窗口已出现 → {t}"
    return True, f"已点击托盘图标「{name}」（未检测到新窗口）"


def _explorer_windows():
    """当前所有资源管理器窗口标题集合"""
    out = set()
    try:
        import win32gui

        def cb(h, _):
            try:
                if win32gui.IsWindowVisible(h):
                    if win32gui.GetClassName(h) in ("CabinetWClass", "ExploreWClass"):
                        t = win32gui.GetWindowText(h)
                        if t:
                            out.add(t.strip())
            except Exception:
                pass
            return True

        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return out


def _explorer_hwnds():
    """当前所有资源管理器窗口句柄集合"""
    out = set()
    try:
        import win32gui

        def cb(h, _):
            try:
                if win32gui.GetClassName(h) in ("CabinetWClass", "ExploreWClass"):
                    out.add(h)
            except Exception:
                pass
            return True

        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return out


def _error_dialogs():
    """当前所有「路径式标题」的错误对话框句柄（#32770，标题以盘符开头）"""
    out = set()
    try:
        import win32gui
    except Exception:
        return out

    def cb(h, _):
        try:
            if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770":
                t = win32gui.GetWindowText(h)
                if t[:2] in ("C:", "D:", "E:", "F:", "G:", "H:"):
                    out.add(h)
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return out


def _open_folder(path, name="", timeout=4.0):
    """打开文件夹。

    判定标准：出现「新的资源管理器窗口句柄」= 成功；
    出现「新的、标题为路径的错误对话框」= 该方式失败，换下一种。

    必须对比调用前后的快照。桌面上可能残留着以前留下的错误框，
    不对比就会把它们误判成本次失败。

    第一种方式用 explorer.exe 直接传路径，不经过 ShellExecute 的目录 open 动词。
    """
    path = os.path.expandvars(str(path).strip().strip('"'))
    if not os.path.isdir(path):
        return False, f"文件夹不存在：{path}"
    path = os.path.abspath(path)
    base = os.path.basename(path.rstrip("\\/")) or path
    before_win = _explorer_hwnds()
    before_dlg = _error_dialogs()

    def _wait_new_window(deadline):
        while time.time() < deadline:
            time.sleep(0.15)
            if _error_dialogs() - before_dlg:
                return "error"
            if _explorer_hwnds() - before_win:
                return "ok"
        return "timeout"

    methods = [
        ("explorer", lambda: subprocess.Popen(
            ["explorer.exe", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL)),
        ("shellexec", lambda: _shellexec_open(path)),
        ("startfile", lambda: os.startfile(path)),
        ("cmd-start", lambda: subprocess.Popen(
            'start "" "%s"' % path, shell=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)),
    ]

    tried = []
    for label, fn in methods:
        try:
            fn()
        except Exception:
            continue
        tried.append(label)
        if _wait_new_window(time.time() + timeout) == "ok":
            return True, f"已打开文件夹「{name or base}」"

    return False, f"打开文件夹失败「{name or base}」（试过 {', '.join(tried) or '无'}）"


def _shellexec_open(path):
    """直接调 64 位 ShellExecuteW，verb=open。失败抛异常。"""
    import ctypes

    se = ctypes.windll.shell32.ShellExecuteW
    se.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                   ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
    se.restype = ctypes.c_void_p
    rc = se(None, "open", path, None, None, 1)
    if rc is None or int(rc) <= 32:
        raise OSError(f"ShellExecuteW 返回 {rc}")


# ================================================================ 按索引打开

_OPENABLE_FILE_KINDS = frozenset(FI.ALL_KINDS - {"folder", "app"})


def _entry_from_path(path, kind_hint=""):
    """按真实路径拼一个索引条目（给路由传来的文件 path 兜底）。

    为什么需要：F10 少数模式下命中的 code 文件，回到 act_open_index 再按
    名字查一次索引时，配置模式可能仍是 common，会被模式过滤掉；用 path
    直接构造条目就绕开了这次重查。
    """
    path = os.path.abspath(path)
    is_dir = os.path.isdir(path)
    name = os.path.basename(path.rstrip("\\/")) or path
    kind = kind_hint or ("folder" if is_dir else FI.classify_kind(name, False))
    if kind == "app" and not is_dir:
        kind = FI.classify_kind(name, False)
    try:
        st = os.stat(path)
        size = 0 if is_dir else int(st.st_size)
        mtime = int(st.st_mtime)
    except OSError:
        size, mtime = 0, 0
    stem, ext = FI.split_name(name, is_dir)
    return {"name": name, "stem": stem, "ext": ext, "kind": kind,
            "path": path, "target": path, "size": size, "mtime": mtime,
            "source": "path"}


def act_open_index(step, params, dry=False):
    """按名字打开索引里的应用/文件夹/文件。

    应用：多种启动方式依次尝试，出现进程就等窗口（原逻辑不变）。
    文件夹：explorer 打开并验证新窗口。
    文件（image/video/audio/doc/code/installer/archive/other）：os.startfile，
    等价于双击；不做进程/窗口探测（那套只对 exe 应用有意义）。
    """
    name = fill(step.get("target", "") or step.get("name", ""), params)
    path_hint = fill(step.get("path", "") or "", params)
    kind_hint = step.get("kind") or ""
    if dry:
        return True, f"[dry] 索引打开「{name}」"

    it = None
    if (path_hint and kind_hint in _OPENABLE_FILE_KINDS
            and os.path.exists(path_hint)):
        # 文件条目：路由已把命中项的 path/kind 一起传进来，直接按路径开，
        # 不再重查索引（避免 F10 少数模式命中后又被当前 common 模式滤掉）。
        it = _entry_from_path(path_hint, kind_hint)
    if it is None:
        it, s = index_find(name)
    if it is None and path_hint and os.path.exists(path_hint):
        it = _entry_from_path(path_hint, kind_hint)
    if it is None and name and os.path.exists(name):
        it = _entry_from_path(name, kind_hint)
    if not it:
        return False, f"索引里没有「{name}」"

    target = (it.get("real_target") or it.get("target")
              or it.get("path") or "")
    kind = kind_hint or it.get("kind", "app")
    low = target.lower()

    # 文件夹：多种方式打开 + 真实验证
    if (kind == "folder") or os.path.isdir(target):
        ok, msg = _open_folder(target, it["name"])
        return ok, msg

    # 文件条目：系统默认程序打开（等价双击）
    if (kind in _OPENABLE_FILE_KINDS
            or (it.get("path") and os.path.isfile(target)
                and kind != "app")):
        if not os.path.isfile(target):
            return False, f"文件不存在：{target}"
        try:
            os.startfile(target)
        except Exception as e:          # noqa: BLE001
            return False, f"打开文件失败：{e}"
        return True, f"已打开文件「{it['name']}」"

    bw, bp = _win_map(), _proc_set()

    # 最优先：已经存在相关窗口（含最小化）→ 直接激活
    try:
        if engine is not None:
            for cand in (it["name"], os.path.splitext(os.path.basename(target))[0]):
                if not cand:
                    continue
                hwnd, wtitle = engine.find_window(cand)
                if hwnd:
                    if engine.focus_window(hwnd):
                        return True, f"已激活「{it['name']}」→ {wtitle}"
    except Exception:
        pass

    # 已在运行 → 直接尝试激活，不重复启动
    if _has_related_process(it["name"], target):
        bw0, bp0 = _win_map(), _proc_set()
        k, d = _find_evidence(bw0, bp0, it["name"], target)
        if k == "window":
            return True, f"「{it['name']}」已在运行 → {d}"
        hwnd, _t = (engine.find_window(it["name"]) if engine else (None, None))
        if hwnd and engine.focus_window(hwnd):
            return True, f"「{it['name']}」已在运行，已尝试激活窗口"

    # 只允许激活、不允许启动的应用：先试托盘图标
    if _is_activate_only(it["name"], target):
        ok, msg = _tray_activate(it["name"], bw, bp)
        if ok:
            return True, msg
        return False, (f"「{it['name']}」没在运行或托盘里没有它；"
                       f"请手动打开一次，之后就能用语音激活了")

    tried = []

    for mname, fn in LAUNCH_METHODS:
        tried.append(mname)
        try:
            r = fn(target)
            if r is False:
                continue
        except Exception:
            continue

        # 短探测：3 秒内出现窗口=成功；出现进程=进入长等待
        started = False
        t0 = time.time()
        while time.time() - t0 < 3.0:
            time.sleep(0.25)
            k, d = _find_evidence(bw, bp, it["name"], target)
            if k == "window":
                return True, f"已打开「{it['name']}」→ {d}"
            if k == "process":
                started = True
                break

        if not started:
            continue    # 这个方式没反应，换下一个

        # 已启动：给窗口最多 12 秒
        t0 = time.time()
        while time.time() - t0 < 12.0:
            time.sleep(0.3)
            k, d = _find_evidence(bw, bp, it["name"], target)
            if k == "window":
                return True, f"已打开「{it['name']}」→ {d}"
            if not _still_alive(it["name"], target):
                return False, f"「{it['name']}」起来后立即退出了（应用自身问题）"
        return True, f"「{it['name']}」进程已启动，但没等到窗口（可能在托盘或加载中）"

    # 全部方式都没反应 → 查是否已开窗口
    hwnd, _t = (engine.find_window(it["name"]) if engine else (None, None))
    if hwnd:
        engine.focus_window(hwnd)
        return True, f"「{it['name']}」已有窗口，已尝试激活"

    return False, f"「{it['name']}」启动失败（试过 {', '.join(tried)}）"


# ================================================================ 剧本动作表

# 动作名 -> 具体实现。router.run_playbook 按 step['action'] 在这里查。
ACTIONS = {
    "open_url": lambda s, p, a, d: act_open_url(s.get("url", ""), p, d),
    "open_app": lambda s, p, a, d: act_open_app(s.get("app", ""), a, p, d),
    "focus": lambda s, p, a, d: act_focus(s.get("app", ""), a, p, d),
    "kill": lambda s, p, a, d: act_kill(fill(s.get("process", ""), p), d),
    "set_volume": lambda s, p, a, d: act_volume(s, p, d),
    "emergency_stop": lambda s, p, a, d: emergency_stop(dry=d),
    "notify": lambda s, p, a, d: act_notify(fill(s.get("text", ""), p), d),
    "wait": lambda s, p, a, d: act_wait(s.get("seconds", 1), d),
    # --- 通用 UI 控制 ---
    "click": lambda s, p, a, d: act_click(s, p, d),
    "input": lambda s, p, a, d: act_input(s, p, d),
    "key": lambda s, p, a, d: act_key(s, p, d),
    "wait_for": lambda s, p, a, d: act_wait_for(s, p, d),
    "ocr_click": lambda s, p, a, d: act_ocr_click(s, p, d),
    "uia_dump": lambda s, p, a, d: act_uia_dump(s, p, d),
    "input_focused": lambda s, p, a, d: act_input_focused(s, p, d),
    "open_index": lambda s, p, a, d: act_open_index(s, p, d),
}
