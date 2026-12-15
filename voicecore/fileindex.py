# -*- coding: utf-8 -*-
"""voicecore.fileindex —— 文件索引 / 三档文件模式的共享规则

这个模块只放**纯规则与小配置**，不碰网络、不碰界面、不扫描磁盘
（扫描在根目录 indexer.py，HTTP 在 lan_voice.py，匹配打分在 matching.py）：

  · 扩展名 → kind 分类（image / video / audio / doc / code / installer /
    archive / folder / other）
  · 三档模式 common / minor / full 允许的 kind 与 source
  · files_config.json 读写（mode / dirs / pinned / disk_order）
  · 中文数字归一化（「二零二四」「二〇二四」→ 2024），只用于索引匹配比较
  · 缩写 / 分词匹配需要的纯文本工具
  · 索引条目的分类与统计工具（给接口 / 测试用）

设计约定（为什么这么拆）：
  · indexer.py 是独立脚本，也能 `python indexer.py` 直接跑；它 import 本模块，
    本模块不能再 import indexer（循环依赖）。
  · matching.py 只做「比较」，模式过滤 / 数字归一化都在这里定义，避免两处
    口径不一致（比如接口显示 common 允许 code、匹配层却放行）。
"""

import json
import os
import re
import tempfile

# 不 import voicecore.config：本模块要能被根目录 indexer.py 独立脚本直接使用，
# 而 config 会顺带 import engine（较重）；项目根目录由本文件位置直接推出。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES_CONFIG_PATH = os.path.join(BASE_DIR, "files_config.json")

# ================================================================ 三档模式

VALID_MODES = ("common", "minor", "full")
MODE_LABELS = {"common": "常用", "minor": "少数", "full": "完全"}

# 常用模式：图片/视频/音频/文档/文件夹/应用；**不含** code/installer/archive/other
COMMON_KINDS = frozenset({"image", "video", "audio", "doc", "folder", "app"})
# 少数模式（按住 F10）：在常用基础上再加 code / installer / archive
MINOR_EXTRA_KINDS = frozenset({"code", "installer", "archive"})
MINOR_KINDS = COMMON_KINDS | MINOR_EXTRA_KINDS
# 完全模式：全部 kind（含 other）
ALL_KINDS = MINOR_KINDS | frozenset({"other"})

# 来源优先级：同分时 recent > pinned > common > full。
# 旧的 app/folder 条目（desktop/startmenu/apppaths/uwp/folder）不在四档来源里，
# 但为了不破坏现有 292 条 app/folder 的匹配行为，给它们与 pinned 同级、
# 并依靠 index.json 里「旧条目在前」的顺序压过同为同分的文件条目；
# 只有 recent 文件能在同分时压过旧条目（recent 是用户刚用过的，理应最优先）。
SOURCE_RANK = {
    "recent": 5,
    "pinned": 4,
    "folder": 4, "desktop": 4, "startmenu": 4, "apppaths": 4, "uwp": 4,
    "common": 3,
    "full": 1,
}
DEFAULT_SOURCE_RANK = 2


def kind_allowed(kind, mode):
    """当前模式下 kind 是否允许被匹配/展示。"""
    kind = kind or "other"
    if mode == "full":
        return True
    if kind in COMMON_KINDS:
        return True
    if mode == "minor" and kind in MINOR_EXTRA_KINDS:
        return True
    return False


def entry_allowed(item, mode):
    """索引条目在指定模式下是否参与匹配。

    两道过滤：
      ① source：非 full 模式排除全盘扫描产生的 source=full 条目
         （即使索引是在 full 模式下建好的，切回 common 也能立刻降级）
      ② kind：按三档模式允许的 kind 过滤
    """
    if not isinstance(item, dict):
        return False
    if mode != "full" and item.get("source") == "full":
        return False
    return kind_allowed(item.get("kind"), mode)


def source_rank(item):
    """同分时的来源优先级（越大越优先）。"""
    return SOURCE_RANK.get((item or {}).get("source"), DEFAULT_SOURCE_RANK)


def is_file_entry(item):
    """是否是文件类条目（新结构），区别于旧的 app/folder 条目。

    旧条目字段：{name, kind, target, source[, real_target]}
    文件条目字段：{name, stem, ext, kind, path, size, mtime, source}
    用「path + stem」双字段识别，避免旧条目以后加 path 字段被误判。
    """
    return (isinstance(item, dict) and "path" in item and "stem" in item
            and "target" not in item)


def file_stats(items):
    """统计索引里的文件条目。返回给接口与测试的统一口径。

    file_count   实际文件数（含 source 任意；不含 kind=folder 的目录条目）
    folder_count 文件索引里的目录条目数
    recent_count source=recent 的条目数（最近文件只收文件，所以都是文件）
    pinned_count source=pinned 的条目数
    by_kind      {kind: n}
    """
    out = {"file_count": 0, "folder_count": 0, "recent_count": 0,
           "pinned_count": 0, "common_count": 0, "full_count": 0,
           "by_kind": {}, "entry_count": 0}
    for it in (items or []):
        if not is_file_entry(it):
            continue
        out["entry_count"] += 1
        kind = it.get("kind") or "other"
        out["by_kind"][kind] = out["by_kind"].get(kind, 0) + 1
        src = it.get("source")
        if src == "recent":
            out["recent_count"] += 1
        elif src == "pinned":
            out["pinned_count"] += 1
        elif src == "common":
            out["common_count"] += 1
        elif src == "full":
            out["full_count"] += 1
        if kind == "folder":
            out["folder_count"] += 1
        else:
            out["file_count"] += 1
    return out


# ================================================================ kind 分类

EXT_KINDS = {
    "image": (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic"),
    "video": (".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv"),
    "audio": (".mp3", ".wav", ".flac", ".m4a", ".ogg"),
    "doc": (".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md"),
    "code": (".py", ".js", ".html", ".css", ".json", ".c", ".cpp"),
    "installer": (".apk", ".msi", ".exe"),
    "archive": (".zip", ".rar", ".7z"),
}

EXT_TO_KIND = {ext: kind for kind, exts in EXT_KINDS.items() for ext in exts}

# 目录名黑名单（小写，任意一层命中即跳过）：
# 系统目录 + 项目/缓存垃圾目录。与任务书一致：
#   C:\Windows / Program Files / Program Files (x86) / ProgramData /
#   $Recycle.Bin / System Volume Information / AppData + node_modules /
#   .venv / __pycache__ / .git + 一些同类系统目录。
SKIP_DIR_NAMES = frozenset({
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "appdata",
    "perflogs", "config.msi", "recovery", "msocache", "windows.old",
    "$windows.~bt", "$windows.~ws", "$winreagent",
    "node_modules", ".venv", "__pycache__", ".git", ".svn", ".hg",
})

# 扫描时跳过的文件（临时文件 / 系统文件 / 快捷方式）。
# 快捷方式不当作文件索引：桌面/开始菜单的 .lnk 已经作为 app 进了旧索引，
# 再按文件索引一遍会出现「打开 微信」命中一个 .lnk 的重复条目。
SKIP_FILE_NAMES = frozenset({
    "thumbs.db", "desktop.ini", "ehthumbs.db", ".ds_store",
    "iconcache.db",
})
SKIP_FILE_SUFFIXES = (
    ".tmp", ".temp", ".part", ".partial", ".crdownload", ".download",
    ".swp", ".swo", ".lock", ".bak",
)
SKIP_FILE_EXTS = frozenset({".lnk", ".url", ".website", ".appref-ms"})
TEMP_PREFIXES = ("~$", ".~")


def classify_kind(name, is_dir=False):
    """按扩展名分类；目录固定为 folder，未知扩展名归 other。"""
    if is_dir:
        return "folder"
    ext = os.path.splitext(name or "")[1].lower()
    return EXT_TO_KIND.get(ext, "other")


def split_name(name, is_dir=False):
    """拆出 (stem, ext)。目录没有扩展名，stem=目录名、ext=""。"""
    name = name or ""
    if is_dir:
        return name, ""
    stem, ext = os.path.splitext(name)
    return stem, ext.lower()


def is_skip_file(name):
    """扫描阶段是否跳过这个文件名（临时/系统/快捷方式）。"""
    low = (name or "").lower()
    if not low:
        return True
    if low.startswith(".") or low.startswith(TEMP_PREFIXES):
        return True
    if low in SKIP_FILE_NAMES:
        return True
    if low.endswith(SKIP_FILE_SUFFIXES):
        return True
    if os.path.splitext(low)[1] in SKIP_FILE_EXTS:
        return True
    return False


def is_skip_dir(name):
    """扫描阶段是否跳过这个目录名。"""
    low = (name or "").lower()
    if not low or low.startswith("."):
        return True
    return low in SKIP_DIR_NAMES


def is_blocked_dir(path):
    """路径里任意一段命中系统/跳过目录名就返回 True。"""
    try:
        p = os.path.normcase(os.path.abspath(path))
        parts = [x for x in re.split(r"[\\/]+", p) if x]
    except Exception:
        return True
    return any(part in SKIP_DIR_NAMES for part in parts)


# Windows 文件属性位：隐藏 / 系统
_FILE_ATTRIBUTE_HIDDEN = 0x2
_FILE_ATTRIBUTE_SYSTEM = 0x4


def is_hidden_or_system(st, name=None):
    """隐藏文件/系统文件判断（Windows 属性 + 点号开头）。"""
    if name and str(name).startswith("."):
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & (_FILE_ATTRIBUTE_HIDDEN | _FILE_ATTRIBUTE_SYSTEM))


# ================================================================ 配置读写

STANDARD_KEYS = ("desktop", "documents", "downloads", "pictures", "videos", "music")
STANDARD_SUBDIRS = {
    "desktop": "Desktop",
    "documents": "Documents",
    "downloads": "Downloads",
    "pictures": "Pictures",
    "videos": "Videos",
    "music": "Music",
}


def standard_dirs():
    """六个标准目录的绝对路径映射（不保证存在，存在性由扫描/前端判断）。"""
    home = os.path.expanduser("~")
    return {k: os.path.join(home, STANDARD_SUBDIRS[k]) for k in STANDARD_KEYS}


def default_files_config():
    """没有 files_config.json 时的默认值：常用模式 + 六个标准目录。"""
    std = standard_dirs()
    return {
        "mode": "common",
        "dirs": [std[k] for k in STANDARD_KEYS],
        "pinned": [],
        "disk_order": [],
    }


def is_abs_path(p):
    """Windows/UNC 绝对路径判断（与 lan_voice._ui_fs_list 同口径）。"""
    p = (p or "").strip()
    return bool(p) and (os.path.isabs(p)
                        or (len(p) >= 2 and p[1] == ":" and p[0].isalpha())
                        or p.startswith("\\\\"))


def clean_path(p):
    """去引号/去首尾空白，展开环境变量；不改变相对路径。"""
    s = str(p or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    s = os.path.expandvars(os.path.expanduser(s))
    return s


def _dedupe_paths(paths):
    seen = set()
    out = []
    for p in paths:
        if not p:
            continue
        key = os.path.normcase(os.path.abspath(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(os.path.abspath(p))
    return out


def coerce_path_list(values, allow_dict=True):
    """把 dirs/pinned 输入规整成绝对路径字符串列表。

    兼容两种元素：字符串路径；或 {"path": "..."} 对象（前端「钉住行」用）。
    相对路径、空串直接丢弃（HTTP 层会先校验并报 400，这里只负责容错）。
    """
    if values is None:
        return []
    if isinstance(values, (str, dict)):
        values = [values]
    out = []
    for v in values:
        if isinstance(v, dict):
            if not allow_dict:
                continue
            v = v.get("path", "")
        if not isinstance(v, str):
            continue
        p = clean_path(v)
        if not p or not is_abs_path(p):
            continue
        out.append(p)
    return _dedupe_paths(out)


def normalize_disk_order(values):
    """磁盘顺序规整：'C:' / 'c:/' / 'C:\\' → 'C:\\'；也允许任意绝对目录。"""
    out = []
    for v in (values or []):
        if not isinstance(v, str):
            continue
        s = clean_path(v)
        if not s:
            continue
        m = re.match(r"^([A-Za-z]):[\\/]*$", s)
        if m:
            s = m.group(1).upper() + ":\\"
        elif not is_abs_path(s):
            continue
        if s not in out:
            out.append(s)
    return out


def load_files_config(path=None):
    """读 files_config.json；不存在/坏掉时回默认值（六个标准目录）。

    读用 utf-8-sig（兼容 PowerShell 写的 BOM），写统一 utf-8 无 BOM。
    注意：dirs 显式为 [] 表示「用户把所有目录都取消了」，不能当成缺省再补回六个。
    """
    cfg = default_files_config()
    p = path or FILES_CONFIG_PATH
    if not os.path.isfile(p):
        return cfg
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except Exception:
        return cfg
    if not isinstance(raw, dict):
        return cfg
    mode = raw.get("mode")
    if mode in VALID_MODES:
        cfg["mode"] = mode
    if "dirs" in raw and isinstance(raw.get("dirs"), list):
        cfg["dirs"] = coerce_path_list(raw.get("dirs"))
    if "pinned" in raw and isinstance(raw.get("pinned"), list):
        cfg["pinned"] = coerce_path_list(raw.get("pinned"))
    if "disk_order" in raw and isinstance(raw.get("disk_order"), list):
        cfg["disk_order"] = normalize_disk_order(raw.get("disk_order"))
    return cfg


def save_files_config(cfg, path=None):
    """原子写 files_config.json（utf-8 无 BOM）。"""
    p = path or FILES_CONFIG_PATH
    data = {
        "mode": cfg.get("mode") if cfg.get("mode") in VALID_MODES else "common",
        "dirs": coerce_path_list(cfg.get("dirs")),
        "pinned": coerce_path_list(cfg.get("pinned")),
        "disk_order": normalize_disk_order(cfg.get("disk_order")),
    }
    d = os.path.dirname(p) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_files_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return data


def current_mode(path=None):
    """当前配置的模式（缺省/非法回 common）。"""
    try:
        mode = load_files_config(path).get("mode")
    except Exception:
        mode = None
    return mode if mode in VALID_MODES else "common"


# ================================================================ 中文数字归一化

# 只做「逐位数字」归一化：二零二四 / 二〇二四 → 2024。
# 不做「一百二十三 → 123」那种带单位的转换 —— 文件名里带「一百」的
# 极可能是「一百个为什么」这类标题，逐位转换会误伤；任务书也只要
# 「二零二四 / 二〇二四 → 2024」这一种。
_CN_DIGITS = {
    "零": "0", "〇": "0", "○": "0",
    "一": "1", "二": "2", "两": "2", "三": "3", "四": "4",
    "五": "5", "六": "6", "七": "7", "八": "8", "九": "9",
}
_CN_NUM_RE = re.compile(r"[零〇○一二两三四五六七八九]{2,}")


def normalize_cn_numbers(text):
    """把连续两个以上的中文数字字符逐位转成阿拉伯数字。

    只在索引匹配层用于「比较」，不写回 index.json，也不改显示名。
    没命中模式时原样返回（保留 None/空串语义）。
    """
    if not text:
        return text or ""
    return _CN_NUM_RE.sub(
        lambda m: "".join(_CN_DIGITS[ch] for ch in m.group(0)), str(text))


# ================================================================ 缩写 / 分词

def _ascii_words(word):
    """把一串 ASCII 字母数字按驼峰拆词：VSCode → ['VS','Code']，OpenWebUI → ['Open','Web','UI']。"""
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|[0-9]+", word)
    return parts or [word]


def abbrev_initials(name):
    """取名字的「首字母缩写」（小写）：Visual Studio Code → vsc。

    · 英文按空格/符号分词，并拆驼峰（VSCode → VS + Code → vsc）
    · 中文连续段取第一个字（「希沃白板 5」→ 希5；只影响纯英文查询，不会误配）
    """
    if not name:
        return ""
    words = re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", str(name))
    chars = []
    for w in words:
        if re.match(r"[A-Za-z0-9]", w):
            for part in _ascii_words(w):
                if part:
                    chars.append(part[0])
        else:
            chars.append(w[0])
    return "".join(chars).lower()


def tokenize_words(text):
    """切词（小写、去标点；中英混排拆成 ASCII 段与中文段）。

    用于「分词匹配」：查询切成词后看每个词是否被候选名覆盖。
    只保留长度 ≥2 的词（单字太容易误命中，比如「的」「了」）。
    """
    s = str(text or "").lower()
    parts = re.split(r"[\s,，。、/\\|_\-+()（）\[\]【】{}<>《》\"'“”‘’:：;；!?！？.]+", s)
    out = []
    seen = set()
    for p in parts:
        for t in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", p):
            t = normalize_cn_numbers(t)
            if len(t) >= 2 and t not in seen:
                seen.add(t)
                out.append(t)
    return out
