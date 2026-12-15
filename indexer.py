# -*- coding: utf-8 -*-
"""
索引器：扫描本机可打开的「应用」「文件夹」和「文件」，生成 index.json

扫描来源：
  应用  · 开始菜单所有 .lnk（当前用户 + 公共）
        · 注册表 App Paths
        · UWP 应用（shell:AppsFolder）
  文件夹 · 桌面 / 文档 / 下载 / 图片 / 视频 / 音乐
        · 各盘根目录下的一级文件夹
        · 用户手动指定目录（config.index_dirs）
  文件  · 六个标准目录 + files_config.json 里的额外目录（常用模式深度 2）
        · Windows Recent（最近 30 个仍存在的文件，source=recent）
        · files_config.json 的 pinned（固定项，source=pinned）
        · 完全模式：全盘扫描（跳过系统目录，深度 3，source=full）
        每个文件条目：{name, stem, ext, kind, path, size, mtime, source}

说明：现有的 app/folder 条目字段结构保持不变（name/kind/target/source），
文件条目追加在其后；文件条目的分类/模式/跳过规则见 voicecore.fileindex。

用法：
  python indexer.py            重建索引
  python indexer.py --reindex  同上（显式写法；--rebuild 保留兼容）
  python indexer.py --show     查看索引
  python indexer.py --find 抖音  测试查找
"""

import os
import sys
import json
import time

from voicecore import fileindex as FI

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "index.json")

START_MENU_DIRS = [
    os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
    os.path.join(os.environ.get("PROGRAMDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
]

USER_DIRS = ["Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"]

# Windows Recent 目录（快速访问的「最近使用的文件」数据源）
RECENT_DIR = os.path.join(os.environ.get("APPDATA", ""),
                          r"Microsoft\Windows\Recent")
RECENT_LIMIT = 30

# 扫描深度：root 的直接子项算第 1 层。
# 常用模式 = 2 层（root 文件 + 一级子目录里的文件）；
# 完全模式 = 3 层（再多一层子目录）。
COMMON_MAX_DEPTH = 2
FULL_MAX_DEPTH = 3

# Recent 里大量是系统通知/伪快捷方式（ms-gamingoverlay、QQ 通知、控制面板项），
# 不进文件索引：先在 .lnk 文件名层面滤掉，减少后面批量解析 .lnk 的开销。
RECENT_SKIP_KEYWORDS = (
    "ms-gamingoverlay", "qqlive-", "notification", "startuptips",
    "ntqq-", "internet.lnk", "uninstall", "卸载程序", "程序和功能",
    "所有任务",
)

# 中文别名 → 系统文件夹
USER_DIR_ALIAS = {
    "Desktop": ["桌面"],
    "Documents": ["文档", "我的文档"],
    "Downloads": ["下载", "下载目录"],
    "Pictures": ["图片", "照片", "我的图片"],
    "Videos": ["视频", "我的视频"],
    "Music": ["音乐", "我的音乐"],
}

SKIP_NAMES = {
    "uninstall", "卸载", "帮助", "help", "readme", "说明", "文档", "documentation",
    "update", "更新", "changelog", "license", "许可", "网站", "website", "官网",
}


def _norm(s):
    return (s or "").strip().lower()


def _read_lnk(path):
    """读快捷方式目标"""
    try:
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        sc = shell.CreateShortCut(path)
        return sc.Targetpath or ""
    except Exception:
        return ""


def scan_desktop_lnk():
    """扫描桌面快捷方式（用户 + 公共）"""
    out = []
    dirs = [
        os.path.join(os.path.expanduser("~"), "Desktop"),
        os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "Desktop"),
    ]
    seen = set()
    for d in dirs:
        if not os.path.isdir(d):
            continue
        try:
            for fn in os.listdir(d):
                if not fn.lower().endswith((".lnk", ".exe", ".url")):
                    continue
                name = os.path.splitext(fn)[0].strip()
                # 去掉“- 快捷方式”后缀
                for suffix in (" - 快捷方式", " - Shortcut"):
                    if name.endswith(suffix):
                        name = name[: -len(suffix)].strip()
                key = _norm(name)
                if not name or key in seen:
                    continue
                seen.add(key)
                out.append({"name": name, "kind": "app",
                            "target": os.path.join(d, fn), "source": "desktop"})
        except Exception:
            pass
    return out


def resolve_lnk_targets(paths):
    """
    批量解析 .lnk 目标路径（一次 PowerShell 调用，避免逐个开销和编码问题）。
    返回 {lnk路径: 目标路径}；解析失败的目标为空串。
    """
    import tempfile
    import subprocess

    paths = [p for p in paths if p and p.lower().endswith(".lnk")]
    if not paths:
        return {}

    tmp_dir = tempfile.gettempdir()
    in_file = os.path.join(tmp_dir, "_dsh_lnk_in.txt")
    out_file = os.path.join(tmp_dir, "_dsh_lnk_out.txt")
    ps1 = os.path.join(tmp_dir, "_dsh_lnk.ps1")

    with open(in_file, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(paths))

    script = f'''
$sh = New-Object -ComObject WScript.Shell
$res = @()
foreach ($p in (Get-Content -LiteralPath "{in_file}" -Encoding UTF8)) {{
    if ([string]::IsNullOrWhiteSpace($p)) {{ continue }}
    try {{
        $sc = $sh.CreateShortcut($p)
        $res += ("$p`t" + $sc.TargetPath)
    }} catch {{
        $res += ("$p`t")
    }}
}}
$res | Set-Content -LiteralPath "{out_file}" -Encoding UTF8
'''
    with open(ps1, "w", encoding="utf-8-sig") as f:
        f.write(script)

    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1],
            capture_output=True, timeout=120)
    except Exception:
        return {}

    result = {}
    try:
        with open(out_file, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) >= 2:
                    result[parts[0]] = parts[1]
    except Exception:
        return {}

    for p in (in_file, out_file, ps1):
        try:
            os.remove(p)
        except Exception:
            pass
    return result


def prune_broken(items):
    """去掉指向不存在目标的条目"""
    lnks = [it["target"] for it in items
            if it["target"].lower().endswith(".lnk")]
    targets = resolve_lnk_targets(lnks)

    kept, dropped = [], []
    for it in items:
        t = it["target"]
        low = t.lower()
        if low.endswith(".lnk"):
            real = targets.get(t, "")
            if real and os.path.exists(real):
                it["real_target"] = real
                kept.append(it)
            else:
                dropped.append(it)
        elif low.startswith("shell:appsfolder"):
            kept.append(it)
        elif os.path.exists(t):
            kept.append(it)
        else:
            dropped.append(it)
    return kept, dropped


def scan_start_menu():
    """扫描开始菜单 → [{name, kind:'app', launch}]"""
    out = []
    seen = set()
    for root in START_MENU_DIRS:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in filenames:
                if not fn.lower().endswith(".lnk"):
                    continue
                full = os.path.join(dirpath, fn)
                name = os.path.splitext(fn)[0].strip()
                key = _norm(name)
                if not name or key in SKIP_NAMES or key in seen:
                    continue
                if any(s in key for s in ("uninstall", "卸载", "帮助", "readme")):
                    continue
                target = _read_lnk(full)
                # 只要 exe 或空（空则用 lnk 本身）
                if target and not target.lower().endswith((".exe", ".bat", ".cmd")):
                    continue
                seen.add(key)
                out.append({
                    "name": name,
                    "kind": "app",
                    "target": target or full,
                    "source": "startmenu",
                })
    return out


def scan_app_paths():
    """注册表 App Paths"""
    out = []
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
            try:
                with winreg.OpenKey(hive, path) as k:
                    i = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(k, i)
                        except OSError:
                            break
                        i += 1
                        try:
                            with winreg.OpenKey(k, sub) as sk:
                                target, _ = winreg.QueryValueEx(sk, "")
                        except OSError:
                            continue
                        if target and os.path.isfile(target):
                            name = os.path.splitext(sub)[0]
                            out.append({"name": name, "kind": "app",
                                        "target": target, "source": "apppaths"})
            except OSError:
                continue
    except Exception:
        pass
    return out


def scan_uwp():
    """UWP 应用（通过 shell:AppsFolder 枚举）"""
    out = []
    try:
        import win32com.client
        shell = win32com.client.Dispatch("Shell.Application")
        folder = shell.NameSpace("shell:AppsFolder")
        if folder is None:
            return []
        for item in folder.Items():
            try:
                name = item.Name
                appid = item.Path   # 形如 包名!App
                if not name or not appid:
                    continue
                out.append({"name": name, "kind": "app",
                            "target": "shell:AppsFolder\\" + appid,
                            "source": "uwp"})
            except Exception:
                continue
    except Exception:
        pass
    return out


def scan_folders(extra_dirs=None):
    """扫描常用文件夹 + 盘符一级目录 → [{name, kind:'folder', target}]"""
    out = []
    seen = set()

    def add(name, path):
        key = _norm(name)
        if not name or key in seen or not path:
            return
        seen.add(key)
        out.append({"name": name, "kind": "folder", "target": path, "source": "folder"})

    home = os.path.expanduser("~")
    for d in USER_DIRS:
        p = os.path.join(home, d)
        if os.path.isdir(p):
            add(d, p)
            # 中文别名
            for alias in USER_DIR_ALIAS.get(d, []):
                add(alias, p)
            try:
                for sub in os.listdir(p)[:300]:
                    sp = os.path.join(p, sub)
                    if os.path.isdir(sp):
                        add(sub, sp)
            except Exception:
                pass

    # 各盘一级目录
    for drive in "CDEFGH":
        root = drive + ":\\"
        if not os.path.isdir(root):
            continue
        add(drive + "盘", root)
        try:
            for sub in os.listdir(root):
                sp = os.path.join(root, sub)
                if os.path.isdir(sp):
                    low = sub.lower()
                    if low in ("windows", "$recycle.bin", "system volume information",
                               "recovery", "program files", "program files (x86)",
                               "programdata", "perflogs", "config.msi"):
                        continue
                    add(sub, sp)
        except Exception:
            pass

    for d in (extra_dirs or []):
        if os.path.isdir(d):
            add(os.path.basename(d.rstrip("\\")) or d, d)
    return out


# ================================================================ 文件扫描

# 文件条目统一的字段结构（顺序固定，方便人看 json；不掺旧条目的 target）
#   name  文件名（含扩展名）或目录名
#   stem  去扩展名的名字（目录 = 目录名）
#   ext   小写扩展名（含点；目录为空串）
#   kind  image/video/audio/doc/code/installer/archive/folder/other
#   path  绝对路径
#   size  字节数（目录为 0）
#   mtime 修改时间（秒级时间戳）
#   source recent / pinned / common / full

_FILE_ATTR_REPARSE = 0x400       # 符号链接/目录联接：跳过，避免死循环


def _file_item(path, name, st, is_dir, source):
    stem, ext = FI.split_name(name, is_dir)
    return {
        "name": name,
        "stem": stem,
        "ext": ext,
        "kind": FI.classify_kind(name, is_dir),
        "path": path,
        "size": 0 if is_dir else int(getattr(st, "st_size", 0) or 0),
        "mtime": int(getattr(st, "st_mtime", 0) or 0),
        "source": source,
    }


def scan_file_dir(root, source="common", max_depth=COMMON_MAX_DEPTH):
    """扫描一个根目录下的文件与子目录（最多 max_depth 层）。

    跳过：隐藏/系统文件、系统目录、node_modules/.venv/__pycache__/.git、
    临时文件（~$ 开头、.tmp/.part/.crdownload 等）、快捷方式（.lnk/.url，
    它们已经由 app 扫描负责，再按文件收一遍会重复）。
    root 本身不作为条目（旧 folder 扫描已经收过它）。
    """
    root = os.path.abspath(root)
    out = []
    if not os.path.isdir(root):
        return out
    if FI.is_blocked_dir(root) or FI.is_skip_dir(os.path.basename(root.rstrip("\\/"))):
        return out

    stack = [(root, 1)]
    while stack:
        cur, level = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        entries.sort(key=lambda e: e.name.lower())
        for e in entries:
            name = e.name
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            # 重解析点（junction/符号链接）一律跳过，防止跨盘递归或死循环
            if (getattr(st, "st_file_attributes", 0) or 0) & _FILE_ATTR_REPARSE:
                continue
            if FI.is_hidden_or_system(st, name):
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if FI.is_skip_dir(name) or FI.is_blocked_dir(e.path):
                    continue
                out.append(_file_item(e.path, name, st, True, source))
                if level < max_depth:
                    stack.append((e.path, level + 1))
            else:
                if FI.is_skip_file(name):
                    continue
                out.append(_file_item(e.path, name, st, False, source))
    return out


def scan_common_files(cfg=None):
    """常用/少数模式的扫描：files_config.dirs（标准目录 + 额外目录），深度 2。"""
    cfg = cfg or FI.load_files_config()
    out = []
    for root in cfg.get("dirs") or []:
        out.extend(scan_file_dir(root, source="common",
                                 max_depth=COMMON_MAX_DEPTH))
    return out


def detect_drives():
    """本机有盘符的驱动器（顺序 C..Z；取不到时退回 C..H 里存在的）。"""
    out = []
    try:
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                out.append(chr(ord("A") + i) + ":\\")
    except Exception:
        for drv in "CDEFGH":
            p = drv + ":\\"
            if os.path.isdir(p):
                out.append(p)
    return out


def full_scan_roots(cfg=None):
    """完全模式的扫描根：所有磁盘 + 用户主目录。

    为什么还要单独扫用户主目录：盘根深度 3 只能到 C:\\Users\\<用户>\\Desktop
    这一层目录，桌面/文档里的文件在第 4 层（盘根算起）会漏掉；主目录单独作为
    根，深度 3 正好覆盖「主目录/桌面/子目录/文件」。
    """
    cfg = cfg or FI.load_files_config()
    roots = []
    for p in FI.normalize_disk_order(cfg.get("disk_order") or []) + detect_drives():
        if p and p not in roots and os.path.isdir(p):
            roots.append(p)
    home = os.path.expanduser("~")
    if home and os.path.isdir(home) and home not in roots:
        roots.append(home)
    return roots


def scan_full_files(cfg=None):
    """完全模式：全盘扫描（跳过系统目录），深度 3，source=full。"""
    cfg = cfg or FI.load_files_config()
    out = []
    for root in full_scan_roots(cfg):
        out.extend(scan_file_dir(root, source="full",
                                 max_depth=FULL_MAX_DEPTH))
    return out


def scan_recent_files(limit=RECENT_LIMIT):
    """Windows Recent → 最近 N 个仍存在的文件（source=recent）。

    做法：按 .lnk 修改时间倒序，先按文件名滤掉系统通知类噪声，再
    批量解析 .lnk 目标（一次 PowerShell，见 resolve_lnk_targets）。
    只收「文件」（目录不算最近文件）；目标不存在、落在系统目录、
    隐藏/临时文件的都跳过。这些文件即使不在常用目录也进索引。
    """
    if not RECENT_DIR or not os.path.isdir(RECENT_DIR):
        return []
    try:
        names = [n for n in os.listdir(RECENT_DIR)
                 if n.lower().endswith(".lnk")]
    except OSError:
        return []
    keep = []
    for n in names:
        low = n.lower()
        if any(k in low for k in RECENT_SKIP_KEYWORDS):
            continue
        keep.append(n)

    def _mtime(n):
        try:
            return os.path.getmtime(os.path.join(RECENT_DIR, n))
        except OSError:
            return 0

    keep.sort(key=_mtime, reverse=True)
    # 多解析一些候选：其中可能有目标已删除/目录/重复的
    candidates = keep[:max(limit * 4, 60)]
    paths = [os.path.join(RECENT_DIR, n) for n in candidates]
    targets = resolve_lnk_targets(paths)

    out = []
    seen = set()
    for lnk in paths:
        target = (targets.get(lnk) or "").strip().strip('"')
        if not target or not os.path.isfile(target):
            continue
        target = os.path.abspath(target)
        if FI.is_blocked_dir(target):
            continue
        base = os.path.basename(target)
        # 目标落在 Windows 目录里的（系统工具等）不算用户文件
        if "\\windows\\" in target.lower():
            continue
        try:
            st = os.stat(target)
        except OSError:
            continue
        if FI.is_hidden_or_system(st, base) or FI.is_skip_file(base):
            continue
        low_t = target.lower()
        if low_t.endswith((".lnk", ".url")):
            continue
        key = os.path.normcase(target)
        if key in seen:
            continue
        seen.add(key)
        out.append(_file_item(target, base, st, False, "recent"))
        if len(out) >= limit:
            break
    return out


def scan_pinned_files(cfg=None):
    """files_config.pinned → 固定项条目（source=pinned，文件或目录都收）。

    固定项是用户显式选择的，不受隐藏/临时/目录黑名单限制（只要求存在）；
    即使不在扫描目录里也进索引。
    """
    cfg = cfg or FI.load_files_config()
    out = []
    seen = set()
    for raw in cfg.get("pinned") or []:
        path = FI.clean_path(raw)
        if not path or not os.path.exists(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        path = os.path.abspath(path)
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        is_dir = os.path.isdir(path)
        name = os.path.basename(path.rstrip("\\/")) or path
        out.append(_file_item(path, name, st, is_dir, "pinned"))
    return out


# 同一路径去重时的来源优先级：recent > pinned > common > full
_SOURCE_ORDER = {"recent": 0, "pinned": 1, "common": 2, "full": 3}


def merge_file_entries(entries):
    """按路径去重：同一文件保留来源优先级最高的一条；输出顺序按来源优先级。"""
    best = {}
    for it in entries:
        path = it.get("path") or ""
        if not path:
            continue
        key = os.path.normcase(os.path.abspath(path))
        old = best.get(key)
        if old is None or (_SOURCE_ORDER.get(it.get("source"), 9)
                           < _SOURCE_ORDER.get(old.get("source"), 9)):
            best[key] = it
    return sorted(best.values(),
                  key=lambda x: (_SOURCE_ORDER.get(x.get("source"), 9),
                                 (x.get("name") or "").lower(),
                                 (x.get("path") or "").lower()))


def scan_files(cfg=None):
    """按当前 files_config.mode 汇总全部文件条目（已去重、已排序）。"""
    cfg = cfg or FI.load_files_config()
    mode = cfg.get("mode") or "common"
    entries = []
    if mode == "full":
        # 全盘先扫（source=full），后面的常用目录/最近/固定会在同路径上覆盖它
        entries += scan_full_files(cfg)
    entries += scan_common_files(cfg)
    entries += scan_recent_files()
    entries += scan_pinned_files(cfg)
    return merge_file_entries(entries)


def build_index():
    t0 = time.time()
    cfg = FI.load_files_config()
    mode = cfg.get("mode") or "common"
    apps = []
    apps += scan_desktop_lnk()
    apps += scan_start_menu()
    apps += scan_app_paths()
    apps += scan_uwp()
    folders = scan_folders(_load_extra_dirs())

    # 去重：同名保留第一个（开始菜单优先）
    merged = {}
    for it in apps + folders:
        k = _norm(it["name"])
        if k and k not in merged:
            merged[k] = it

    # 校验：去掉指向已不存在目标的条目
    kept, dropped = prune_broken(list(merged.values()))
    merged = {_norm(it["name"]): it for it in kept}

    # 文件类条目（新）：不参与上面按 name 的去重，单独按 path 去重
    file_entries = scan_files(cfg)
    fstats = FI.file_stats(file_entries)

    data = {
        "_说明": "自动生成，勿手改。重建：python indexer.py",
        "_生成时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        "_统计": {"应用": len(apps), "文件夹": len(folders),
                  "去重后": len(merged), "失效已剔除": len(dropped),
                  "文件": fstats["file_count"],
                  "目录条目": fstats["folder_count"],
                  "最近": fstats["recent_count"],
                  "固定": fstats["pinned_count"]},
        "_文件模式": mode,
        # 记下影响「文件索引内容」的配置快照：full 与否 + 目录 + 固定项 + 盘序。
        # common 与 minor 的索引内容相同（minor 只是匹配时多放行 code/installer/archive），
        # 所以快照只记 full 布尔；lan_voice 用它判断是否需要重建（needs_rebuild）。
        "_文件配置": {
            "full": mode == "full",
            "dirs": list(cfg.get("dirs") or []),
            "pinned": list(cfg.get("pinned") or []),
            "disk_order": list(cfg.get("disk_order") or []),
        },
        "items": list(merged.values()) + file_entries,
    }
    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)

    cost = time.time() - t0
    print(f"索引完成：应用 {len(apps)}，文件夹 {len(folders)}，去重后 {len(merged)}，"
          f"文件 {fstats['file_count']}，目录 {fstats['folder_count']}"
          f"（最近 {fstats['recent_count']} / 固定 {fstats['pinned_count']}，"
          f"模式 {mode}）")
    print(f"耗时 {cost:.1f}s → {INDEX_PATH}")
    return data


def load_index():
    if not os.path.isfile(INDEX_PATH):
        return []
    try:
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("items", [])
    except Exception:
        return []


def _load_extra_dirs():
    try:
        with open(os.path.join(BASE_DIR, "apps.json"), encoding="utf-8") as f:
            env = json.load(f).get("_环境", {})
        return env.get("index_dirs", []) or []
    except Exception:
        return []


def main():
    args = sys.argv[1:]
    if not args:
        build_index()
        return
    if args[0] == "--show":
        items = load_index()
        all_f = FI.file_stats(items)
        print(f"共 {len(items)} 项（应用/文件夹 {len(items) - all_f['entry_count']}，"
              f"文件 {all_f['file_count']}，目录条目 {all_f['folder_count']}，"
              f"最近 {all_f['recent_count']}，固定 {all_f['pinned_count']}）")
        for it in items[:80]:
            loc = it.get("target") or it.get("path") or ""
            print(f"  [{it['kind']:<9}] {it['name']:<28} {loc[:70]}")
        return
    if args[0] == "--find":
        kw = args[1] if len(args) > 1 else ""
        items = load_index()
        hits = [it for it in items if kw.lower() in it["name"].lower()]
        if not hits:
            print(f"没找到「{kw}」")
        for it in hits[:15]:
            loc = it.get("target") or it.get("path") or ""
            print(f"  [{it['kind']:<9}] {it['name']:<26} {loc[:70]}")
        return
    if args[0] in ("--rebuild", "--reindex"):
        build_index()
        return
    print(f"未知参数：{args[0]}\n用法：python indexer.py [--reindex|--rebuild|--show|--find 关键词]")


if __name__ == "__main__":
    main()
