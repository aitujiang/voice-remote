# -*- coding: utf-8 -*-
"""
通用 UI 控制引擎（Windows，纯 comtypes 实现，零额外依赖）

定位管线：
  L1  UIA 结构查找 + 缓存批量取属性   ← 主力，目标 10-100ms
  L2  元素快照模糊匹配（繁简/编辑距离）
  L3  Windows 内置 OCR 文字定位        ← 兜底（需 winsdk，可选）

调试：
  python engine.py --windows
  python engine.py --dump 记事本
  python engine.py --click 记事本 --text 保存
  python engine.py --ocr 记事本
"""

import os
import sys
import time

# ---------------------------------------------------------------- UIA 绑定

UIA_OK = False
UIA = None
_iuia = None
_err = None

try:
    from comtypes.client import GetModule, CreateObject
    GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as _UIA
    UIA = _UIA
    _iuia = CreateObject(_UIA.CUIAutomation, interface=_UIA.IUIAutomation)
    UIA_OK = True
except Exception as e:
    _err = repr(e)

# 常用常量
CT = {
    "Button": 50000, "Calendar": 50001, "CheckBox": 50002, "ComboBox": 50003,
    "Edit": 50004, "Hyperlink": 50005, "Image": 50006, "ListItem": 50007,
    "List": 50008, "Menu": 50009, "MenuBar": 50010, "MenuItem": 50011,
    "ProgressBar": 50012, "RadioButton": 50013, "ScrollBar": 50014,
    "Slider": 50015, "Spinner": 50016, "StatusBar": 50017, "Tab": 50018,
    "TabItem": 50019, "Text": 50020, "ToolBar": 50021, "ToolTip": 50022,
    "Tree": 50023, "TreeItem": 50024, "Custom": 50025, "Group": 50026,
    "Thumb": 50027, "DataGrid": 50028, "DataItem": 50029, "Document": 50030,
    "SplitButton": 50031, "Window": 50033, "Pane": 50033 + 0, "Header": 50034,
    "HeaderItem": 50035, "Table": 50036, "TitleBar": 50037, "Separator": 50038,
}
# 修正 Pane
CT["Pane"] = 50033
CT["Window"] = 50032

CT_NAME = {v: k for k, v in CT.items()}
# 重复值取第一个
for _k, _v in CT.items():
    CT_NAME.setdefault(_v, _k)

INTERACTIVE_TYPES = [
    CT["Button"], CT["Edit"], CT["CheckBox"], CT["Hyperlink"], CT["ListItem"],
    CT["MenuItem"], CT["TabItem"], CT["ComboBox"], CT["RadioButton"],
    CT["TreeItem"], CT["SplitButton"], CT["DataItem"],
]

ID_NAME = 30005
ID_AID = 30011
ID_CTYPE = 30003
ID_RECT = 30001
ID_ENABLED = 30010
ID_OFFSCREEN = 30022

PAT_INVOKE = 10000
PAT_SELECTIONITEM = 10010
PAT_VALUE = 10002
PAT_TOGGLE = 10015

TS_CHILDREN = 2
TS_DESCENDANTS = 4
TS_SUBTREE = 7


# ---------------------------------------------------------------- 文本匹配

_T2S = {}
for _a, _b in [
    ("打開關閉導視頻這個麼嗎來說聽話聲瀏覽網頁專註動電視樂戲遊應軟體檔設點擊確認選擇幫請給現後東長時還從對錯過進號處轉錢買賣價線連續測試驗證錄製複總結數據計劃畫圖",
     "打开关闭导视频这个么吗来说听话声浏览网页专专注动电视乐戏游应软体档设点击确认选择帮请给现后东长时还从对错过进号处转钱买卖价线连续测试验证录制复总结数据计划画图")]:
    for _ca, _cb in zip(_a, _b):
        if _ca != _cb:
            _T2S[_ca] = _cb


def t2s(text):
    if not text:
        return text
    return "".join(_T2S.get(ch, ch) for ch in text)


def norm(text):
    if not text:
        return ""
    s = t2s(str(text))
    drop = " \t\r\n，。！？、.!?~·-—「」【】()（）\"'“”‘’_/\\|&:："
    return "".join(ch for ch in s if ch not in drop).lower()


def edit_distance(a, b):
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if not la:
        return lb
    if not lb:
        return la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[lb]


def is_one_edit_apart(a, b):
    """两个串只差一个错字（同长度替换 / 多一字 / 少一字）。

    语音识别常把「新建」听成「新键」，长度相同只差一个字。
    这类近似足够可靠（两字词不会只差一个字还撞车），
    而 score_match 按 1-距离/长度 算只有 35 分，会被门限挡掉。
    """
    if not a or not b:
        return False
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = sum(1 for x, y in zip(a, b) if x != y)
        return diff == 1
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def score_match(needle, hay):
    if not needle or not hay:
        return 0
    if needle == hay:
        return 100
    if hay.startswith(needle):
        return 92
    if needle in hay:
        return 86
    if hay in needle:
        return 78
    d = edit_distance(needle, hay)
    m = max(len(needle), len(hay))
    if not m:
        return 0
    r = 1.0 - d / m
    base = int(r * 70) if r >= 0.5 else 0
    # 单字差异的语音纠错：给一个刚好越过门限(58)的分数
    if d == 1 and is_one_edit_apart(needle, hay):
        base = max(base, 62)
    return base


# ---------------------------------------------------------------- 窗口

try:
    import win32gui
    import win32con
    HAS_WIN32 = True
except Exception:
    HAS_WIN32 = False


def list_windows():
    if not HAS_WIN32:
        return []
    out = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            t = win32gui.GetWindowText(hwnd)
            if t and t.strip():
                try:
                    cls = win32gui.GetClassName(hwnd)
                except Exception:
                    cls = ""
                out.append((hwnd, t, cls))
        return True

    win32gui.EnumWindows(cb, None)
    return out


def find_window(keyword):
    kw = norm(keyword)
    if not kw:
        return None, None
    best = (None, None, 0)
    for hwnd, title, _c in list_windows():
        s = score_match(kw, norm(title))
        if s > best[2]:
            best = (hwnd, title, s)
    return (best[0], best[1]) if best[2] >= 60 else (None, None)


def foreground():
    if not HAS_WIN32:
        return None, None
    h = win32gui.GetForegroundWindow()
    try:
        return h, win32gui.GetWindowText(h)
    except Exception:
        return h, ""


def focus_window(hwnd):
    if not HAS_WIN32 or not hwnd:
        return False
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.06)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 元素读取

def _el_props(el):
    """读一个元素的关键属性；失败返回 None"""
    try:
        name = el.CurrentName or ""
    except Exception:
        name = ""
    try:
        aid = el.CurrentAutomationId or ""
    except Exception:
        aid = ""
    try:
        ct = int(el.CurrentControlType)
    except Exception:
        ct = 0
    try:
        r = el.CurrentBoundingRectangle
        rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        rect = None
    return {"name": name.strip(), "aid": (aid or "").strip(),
            "ctype": CT_NAME.get(ct, str(ct)), "ct": ct, "rect": rect, "el": el}


def _make_condition_for_types(types):
    """尽量用一个条件表达多个控件类型"""
    if not UIA_OK:
        return None
    conds = []
    for t in types:
        try:
            conds.append(_iuia.CreatePropertyCondition(ID_CTYPE, t))
        except Exception:
            pass
    if not conds:
        return None
    if len(conds) == 1:
        return conds[0]
    # 尝试变参 OrCondition
    try:
        return _iuia.CreateOrCondition(conds[0], conds[1], *conds[2:])
    except Exception:
        pass
    # 退化为两两嵌套
    try:
        cur = conds[0]
        for c in conds[1:]:
            cur = _iuia.CreateOrCondition(cur, c)
        return cur
    except Exception:
        return None


# 快照缓存
_CACHE = {}
TTL = 0.55


def element_from_hwnd(hwnd):
    if not UIA_OK:
        return None
    try:
        return _iuia.ElementFromHandle(hwnd)
    except Exception:
        return None


def snapshot(hwnd, force=False, ttl=TTL, max_n=400):
    """
    返回窗口内可交互元素列表。
    优先 FindAll(OrCondition)，一次 IPC 拿全部。
    """
    if not UIA_OK or not hwnd:
        return []

    now = time.time()
    if not force:
        hit = _CACHE.get(hwnd)
        if hit and now - hit[0] < ttl:
            return hit[1]

    items = []
    root = element_from_hwnd(hwnd)
    if root is None:
        return []

    cond = _make_condition_for_types(INTERACTIVE_TYPES)
    arr = None
    try:
        if cond is not None:
            arr = root.FindAll(TS_DESCENDANTS, cond)
    except Exception:
        arr = None

    # 退化：真条件 + 客户端过滤
    if arr is None:
        try:
            arr = root.FindAll(TS_DESCENDANTS, _iuia.CreateTrueCondition())
        except Exception:
            arr = None

    if arr is not None:
        try:
            n = arr.Length
        except Exception:
            n = 0
        for i in range(min(n, max_n * 4)):
            try:
                el = arr.GetElement(i)
            except Exception:
                continue
            p = _el_props(el)
            if not p or (not p["name"] and not p["aid"]):
                continue
            if p["ct"] and p["ct"] not in INTERACTIVE_TYPES and cond is None:
                continue
            r = p["rect"]
            if r and (r[2] - r[0] <= 0 or r[3] - r[1] <= 0):
                continue
            items.append(p)
            if len(items) >= max_n:
                break

    _CACHE[hwnd] = (now, items)
    return items


def invalidate(hwnd=None):
    if hwnd is None:
        _CACHE.clear()
    else:
        _CACHE.pop(hwnd, None)


def find_element(text, hwnd=None, ctype=None, min_score=58, force=False):
    """跨窗口（或指定窗口）找最像的元素 → (item, score, hwnd)"""
    needle = norm(text)
    if not needle:
        return None, 0, None

def _is_real_dialog(hwnd):
    """是不是真正的对话框（#32770 / 带标题的弹窗），而不是 CEF/Qt 内部的隐藏宿主窗口"""
    try:
        import win32gui
        cls = win32gui.GetClassName(hwnd) or ""
        if cls == "#32770":
            return True
        # Chromium/Qt 内部窗口类，不是用户眼里的窗口
        if cls.startswith(("Chrome_WidgetWin", "CEF-", "Qt", "ApplicationFrame")):
            return False
        return bool(win32gui.GetWindowText(hwnd))
    except Exception:
        return False


def find_element(text, hwnd=None, ctype=None, min_score=58, force=False,
                 foreground_first=True, max_windows=10):
    """找最像的元素 → (item, score, hwnd)

    搜索顺序（foreground_first=True 时）：
      1. 前台窗口
      2. 当前进程弹出的真实对话框（#32770）
      3. 其它可见窗口

    刻意不按窗口标题去猜——「打开」这类短词会命中一堆无关窗口，
    比如标题里带「打开」的 CEF 宿主窗口，结果在错误的地方找控件。
    """
    needle = norm(text)
    if not needle:
        return None, 0, None

    targets = []
    if hwnd:
        targets = [hwnd]
    else:
        fh, _ft = foreground()
        if foreground_first and fh:
            targets.append(fh)
        import win32process
        try:
            import psutil
            my_pid = os.getpid()
        except Exception:
            my_pid = 0
        for h, _t, _c in list_windows():
            if h in targets:
                continue
            if _is_real_dialog(h):
                targets.append(h)
        for h, _t, _c in list_windows():
            if h not in targets:
                targets.append(h)

    best = (None, 0, None)
    for h in targets[:max_windows]:
        for it in snapshot(h, force=force):
            if ctype and ctype.lower() not in it["ctype"].lower():
                continue
            s = max(score_match(needle, norm(it["name"])),
                    score_match(needle, norm(it["aid"])))
            if s <= 0:
                continue
            if it["ctype"] in ("Button", "MenuItem", "Hyperlink", "TabItem"):
                s = min(100, s + 3)
            if s > best[1]:
                best = (it, s, h)
        if best[1] >= 95:
            break

    return best if best[1] >= min_score else (None, 0, None)


# ---------------------------------------------------------------- 动作

def _pattern(el, pid, iface):
    try:
        unk = el.GetCurrentPattern(pid)
        if unk is None:
            return None
        return unk.QueryInterface(iface)
    except Exception:
        return None


def click(hwnd=None, text=None, ctype=None, min_score=58, use_mouse=False):
    if not UIA_OK:
        return False, f"UIA 不可用：{_err}"

    it, s, h = find_element(text, hwnd=hwnd, ctype=ctype, min_score=min_score)
    if not it:
        return False, f"找不到元素「{text}」"

    el = it["el"]
    label = f"{it['name'] or it['aid']}({it['ctype']} {s}分)"

    if not use_mouse:
        # 1) Invoke（免鼠标，最快最稳）
        p = _pattern(el, PAT_INVOKE, UIA.IUIAutomationInvokePattern)
        if p:
            try:
                p.Invoke()
                return True, f"Invoke 点击 {label}"
            except Exception:
                pass
        # 2) SelectionItem
        p = _pattern(el, PAT_SELECTIONITEM, UIA.IUIAutomationSelectionItemPattern)
        if p:
            try:
                p.Select()
                return True, f"Select 选中 {label}"
            except Exception:
                pass
        # 3) Toggle
        p = _pattern(el, PAT_TOGGLE, UIA.IUIAutomationTogglePattern)
        if p:
            try:
                p.Toggle()
                return True, f"Toggle 切换 {label}"
            except Exception:
                pass

    # 4) 鼠标点中心
    r = it["rect"]
    if not r:
        return False, f"元素没有坐标：{label}"
    try:
        if h:
            focus_window(h)
        import ctypes
        x, y = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
        ctypes.windll.user32.SetCursorPos(x, y)
        time.sleep(0.03)
        ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0)
        time.sleep(0.02)
        ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0)
        return True, f"鼠标点击 {label} @({x},{y})"
    except Exception as e:
        return False, f"点击失败：{e}"


def set_value(hwnd=None, text=None, value="", ctype="Edit", clear=True):
    """填输入框：优先 ValuePattern（瞬时），否则聚焦+键盘输入"""
    if not UIA_OK:
        return False, f"UIA 不可用：{_err}"

    it, s, h = find_element(text, hwnd=hwnd, ctype=ctype, min_score=50)
    if not it:
        return False, f"找不到输入框「{text}」"

    el = it["el"]
    try:
        if h:
            focus_window(h)
        el.SetFocus()
    except Exception:
        pass

    p = _pattern(el, PAT_VALUE, UIA.IUIAutomationValuePattern)
    if p:
        try:
            if clear:
                p.SetValue(value)
            else:
                old = ""
                try:
                    old = p.CurrentValue or ""
                except Exception:
                    pass
                p.SetValue(old + value)
            return True, f"已输入「{value}」到 {it['name'] or it['aid']}"
        except Exception:
            pass

    # 键盘输入
    try:
        import ctypes
        time.sleep(0.05)
        # 用 SendInput 逐字符
        for ch in value:
            ctypes.windll.user32.VkKeyScanW  # noqa
        # 简化：用 win32api 的 keybd_event 走剪贴板更稳
        import subprocess
        old = None
        try:
            import win32clipboard
            win32clipboard.OpenClipboard()
            try:
                old = win32clipboard.GetClipboardData()
            except Exception:
                old = None
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(value)
            win32clipboard.CloseClipboard()
            time.sleep(0.05)
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "$w=New-Object -ComObject WScript.Shell; $w.SendKeys('^v')"],
                capture_output=True, timeout=5)
            return True, f"粘贴输入到 {it['name'] or it['aid']}"
        except Exception:
            pass
    except Exception as e:
        return False, f"输入失败：{e}"

    return False, "该控件不支持输入"


def set_focused_value(value):
    """往当前获得焦点的输入框写文字（语音听写用）"""
    if not UIA_OK:
        return False, f"UIA 不可用：{_err}"
    try:
        el = _iuia.GetFocusedElement()
    except Exception as e:
        return False, f"取焦点失败：{e}"
    if el is None:
        return False, "没有焦点元素"

    p = _pattern(el, PAT_VALUE, UIA.IUIAutomationValuePattern)
    if p:
        try:
            p.SetValue(value)
            try:
                nm = el.CurrentName or "焦点控件"
            except Exception:
                nm = "焦点控件"
            return True, f"已写入「{value}」到 {nm}"
        except Exception:
            pass

    # 退化为 SendKeys（仅 ASCII 安全，中文走剪贴板）
    try:
        import subprocess
        import win32clipboard
        win32clipboard.OpenClipboard()
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(value)
        win32clipboard.CloseClipboard()
        time.sleep(0.05)
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "$w=New-Object -ComObject WScript.Shell; $w.SendKeys('^v')"],
                       capture_output=True, timeout=6)
        return True, f"已粘贴「{value}」到焦点控件"
    except Exception as e:
        return False, f"写入失败：{e}"


def send_keys(keys, hwnd=None):
    try:
        if hwnd:
            focus_window(hwnd)
        import subprocess
        escaped = keys.replace("'", "''")
        ps = ("$w=New-Object -ComObject WScript.Shell; $w.SendKeys('%s')" % escaped)
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=6)
        return True, f"已发送按键 {keys}"
    except Exception as e:
        return False, f"按键失败：{e}"


def wait_for_text(text, hwnd=None, timeout=5.0):
    start = time.time()
    while time.time() - start < timeout:
        invalidate(hwnd)
        it, _s, _h = find_element(text, hwnd=hwnd, min_score=58, force=True)
        if it:
            return True, f"出现({time.time()-start:.2f}s)"
        time.sleep(0.12)
    return False, f"未出现({timeout}s)"


# ---------------------------------------------------------------- OCR 兜底

HAS_OCR = False
try:
    import winsdk  # noqa
    HAS_OCR = True
except Exception:
    pass


def grab_window_image(hwnd):
    try:
        from PIL import ImageGrab
    except ImportError:
        return None
    if not HAS_WIN32:
        return None
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        return ImageGrab.grab(bbox=(l + 8, t + 4, r - 8, b - 8), all_screens=True)
    except Exception:
        return None


def ocr_boxes(image):
    if not HAS_OCR or image is None:
        return []
    try:
        import asyncio
        from winsdk.windows.media.ocr import OcrEngine
        from winsdk.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
        from winsdk.windows.security.cryptography import CryptographicBuffer
        from winsdk.windows.globalization import Language

        eng = None
        for tag in ("zh-Hans-CN", "zh-CN", "en-US"):
            try:
                eng = OcrEngine.try_create_from_language(Language(tag))
                if eng:
                    break
            except Exception:
                continue
        if eng is None:
            try:
                eng = OcrEngine.try_create_from_user_profile_languages()
            except Exception:
                eng = None
        if not eng:
            return []

        w, h = image.size
        buf = CryptographicBuffer.create_from_byte_array(
            image.convert("RGBA").tobytes())
        bmp = SoftwareBitmap.create_copy_from_buffer(
            buf, BitmapPixelFormat.RGBA8, w, h)

        async def _run():
            return await eng.recognize_async(bmp)

        res = asyncio.run(_run())
        out = []
        for line in res.lines:
            for word in line.words:
                r = word.bounding_rect
                out.append({"text": word.text,
                            "rect": (int(r.x), int(r.y),
                                     int(r.x + r.width), int(r.y + r.height))})
        return out
    except Exception:
        return []


def ocr_find(hwnd, text):
    img = grab_window_image(hwnd)
    if img is None:
        return None
    boxes = ocr_boxes(img)
    needle = norm(text)
    best, bs = None, 0
    for b in boxes:
        s = score_match(needle, norm(b["text"]))
        if s > bs:
            best, bs = b, s
    if not best or bs < 55:
        return None
    try:
        l, t, _r, _b = win32gui.GetWindowRect(hwnd)
    except Exception:
        return None
    ox, oy = l + 8, t + 4
    x0, y0, x1, y1 = best["rect"]
    return ((ox + (x0 + x1) // 2), (oy + (y0 + y1) // 2), bs)


def ocr_click(hwnd, text):
    hit = ocr_find(hwnd, text)
    if not hit:
        return False, f"OCR 未找到「{text}」"
    x, y, s = hit
    try:
        import ctypes
        focus_window(hwnd)
        ctypes.windll.user32.SetCursorPos(x, y)
        time.sleep(0.03)
        ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0)
        time.sleep(0.02)
        ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0)
        return True, f"OCR 点击「{text}」@({x},{y}) 分数{s}"
    except Exception as e:
        return False, f"点击失败：{e}"


# ---------------------------------------------------------------- 托盘图标（Win10）

def _click_point(x, y):
    try:
        import ctypes
        ctypes.windll.user32.SetCursorPos(int(x), int(y))
        time.sleep(0.05)
        ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0)
        time.sleep(0.03)
        ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0)
        return True
    except Exception:
        return False


def _tray_toolbars():
    """返回 [(区域, 工具栏hwnd)]：可见区 / 折叠区"""
    out = []
    try:
        import win32gui
        shell = win32gui.FindWindow("Shell_TrayWnd", None)
        if shell:
            notify = win32gui.FindWindowEx(shell, 0, "TrayNotifyWnd", None)
            if notify:
                pager = win32gui.FindWindowEx(notify, 0, "SysPager", None)
                tb = win32gui.FindWindowEx(pager or notify, 0, "ToolbarWindow32", None)
                if tb:
                    out.append(("visible", tb))
        ov = win32gui.FindWindow("NotifyIconOverflowWindow", None)
        if ov:
            tb = win32gui.FindWindowEx(ov, 0, "ToolbarWindow32", None)
            if tb:
                out.append(("overflow", tb))
    except Exception:
        pass
    return out


def _iaccessible(hwnd):
    """取窗口的 IAccessible 接口（用于读托盘图标）"""
    try:
        from comtypes.client import GetModule
        GetModule("oleacc.dll")
        from comtypes.gen import Accessibility
    except Exception:
        return None
    try:
        import ctypes
        from ctypes import POINTER, byref
        oleacc = ctypes.oledll.oleacc
        pacc = POINTER(Accessibility.IAccessible)()
        hr = oleacc.AccessibleObjectFromWindow(
            hwnd, -4,   # OBJID_CLIENT
            byref(Accessibility.IAccessible._iid_), byref(pacc))
        if hr != 0:
            return None
        return pacc
    except Exception:
        return None


def tray_list():
    """列出托盘图标：[{area,name,rect}]"""
    out = []
    for area, tb in _tray_toolbars():
        acc = _iaccessible(tb)
        if acc is None:
            continue
        try:
            n = acc.accChildCount
        except Exception:
            n = 0
        for i in range(1, (n or 0) + 1):
            try:
                name = acc.accName(i) or ""
                loc = acc.accLocation(i)
                if not name or loc is None:
                    continue
                l, t, w, h = loc
                out.append({"area": area, "name": name,
                            "rect": (int(l), int(t), int(l + w), int(t + h))})
            except Exception:
                continue
    return out


def open_tray_overflow():
    """点开「^」展开折叠区"""
    try:
        import win32gui
        shell = win32gui.FindWindow("Shell_TrayWnd", None)
        if not shell:
            return False
        btn = 0
        picked = 0
        while True:
            btn = win32gui.FindWindowEx(shell, btn, "Button", None)
            if not btn:
                break
            title = win32gui.GetWindowText(btn) or ""
            if ("通知" in title or "Notification" in title
                    or "隐藏" in title or "展开" in title):
                picked = btn
                break
        if not picked:
            return False
        l, t, r, b = win32gui.GetWindowRect(picked)
        return _click_point((l + r) // 2, (t + b) // 2)
    except Exception:
        return False


def tray_click(name, min_score=65):
    """按名字点托盘图标（找不到会先展开折叠区再找）"""
    needle = norm(name)
    if not needle:
        return False, "名字为空"

    icons = tray_list()
    best, bs = None, 0
    for ic in icons:
        s = score_match(needle, norm(ic["name"]))
        if s > bs:
            best, bs = ic, s

    if (best is None or bs < min_score):
        if open_tray_overflow():
            time.sleep(0.6)
            icons = tray_list()
            best, bs = None, 0
            for ic in icons:
                s = score_match(needle, norm(ic["name"]))
                if s > bs:
                    best, bs = ic, s

    if best is None or bs < min_score:
        names = [ic["name"] for ic in icons]
        return False, f"托盘里没找到「{name}」(现有: {', '.join(names[:10])})"

    l, t, r, b = best["rect"]
    if _click_point((l + r) // 2, (t + b) // 2):
        return True, f"已点击托盘「{best['name']}」"
    return False, "点击托盘失败"


# ---------------------------------------------------------------- CLI

def dump(hwnd, title=""):
    print(f"=== {title} (hwnd={hwnd}) ===")
    t0 = time.time()
    items = snapshot(hwnd, force=True)
    cost = int((time.time() - t0) * 1000)
    print(f"可交互元素 {len(items)} 个，快照耗时 {cost}ms")
    for i, it in enumerate(items[:60], 1):
        print(f"  {i:3d}. [{it['ctype']:<12}] {it['name']!r} aid={it['aid']!r} rect={it['rect']}")
    if len(items) > 60:
        print(f"  ... 还有 {len(items)-60} 个")


def main():
    args = sys.argv[1:]
    print(f"UIA={UIA_OK} WIN32={HAS_WIN32} OCR={HAS_OCR}")
    if not UIA_OK:
        print("UIA 初始化失败：", _err)
        return

    if not args or args[0] == "--windows":
        for hwnd, title, cls in list_windows():
            print(f"  {hwnd:>9} | {cls[:22]:<22} | {title[:55]}")
        return

    if args[0] == "--dump":
        hwnd, title = find_window(args[1] if len(args) > 1 else "")
        if not hwnd:
            print("找不到窗口")
            return
        dump(hwnd, title)
        return

    if args[0] == "--click":
        kw = args[1]
        text = args[args.index("--text") + 1] if "--text" in args else kw
        hwnd, title = find_window(kw)
        print(f"窗口：{title}")
        t0 = time.time()
        ok, msg = click(hwnd=hwnd, text=text)
        print(f"{'OK' if ok else 'XX'} {msg} ({int((time.time()-t0)*1000)}ms)")
        return

    if args[0] == "--ocr":
        hwnd, title = find_window(args[1] if len(args) > 1 else "")
        if not hwnd:
            print("找不到窗口")
            return
        img = grab_window_image(hwnd)
        t0 = time.time()
        boxes = ocr_boxes(img)
        print(f"{title}: {len(boxes)} 词, {int((time.time()-t0)*1000)}ms")
        for b in boxes[:30]:
            print(f"  {b['text']!r} {b['rect']}")
        return

    print("用法: --windows | --dump <标题> | --click <标题> [--text 文字] | --ocr <标题>")


if __name__ == "__main__":
    main()
