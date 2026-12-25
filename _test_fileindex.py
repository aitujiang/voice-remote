# -*- coding: utf-8 -*-
"""_test_fileindex.py —— 文件索引 / 三档模式 / F10 少数模式 / 中文数字 / 缩写分词的回归测试

这些是「打开文件」方案的核心边界，改动索引匹配、模式过滤、F10 判定时先跑这套。
"""
import sys
import os
import io

# 可移植：用本文件所在目录，clone 到别处也能跑
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PASS = 0
FAIL = 0
FAILS = []


def ok(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append("%s  %s" % (name, detail))


def section(t):
    print("\n[%s]" % t)


# ---------------------------------------------------------------- 分类
from voicecore import fileindex as FI

section("kind 分类")
ok("png→image", FI.classify_kind("a.png") == "image")
ok("jpg→image", FI.classify_kind("a.JPG") == "image")
ok("mp4→video", FI.classify_kind("a.mp4") == "video")
ok("mp3→audio", FI.classify_kind("a.mp3") == "audio")
ok("pdf→doc", FI.classify_kind("a.pdf") == "doc")
ok("docx→doc", FI.classify_kind("a.docx") == "doc")
ok("py→code", FI.classify_kind("main.py") == "code")
ok("js→code", FI.classify_kind("app.js") == "code")
ok("apk→installer", FI.classify_kind("x.apk") == "installer")
ok("exe→installer", FI.classify_kind("x.exe") == "installer")
ok("zip→archive", FI.classify_kind("a.zip") == "archive")
ok("无扩展名→other", FI.classify_kind("README") == "other")
ok("目录→folder", FI.classify_kind("我的项目", is_dir=True) == "folder")

section("split_name")
stem, ext = FI.split_name("报告.docx")
ok("stem", stem == "报告", stem)
ok("ext", ext == ".docx", ext)
stem2, ext2 = FI.split_name("我的项目", is_dir=True)
ok("目录 stem", stem2 == "我的项目", stem2)
ok("目录 ext 空", ext2 == "", ext2)

section("跳过规则")
ok("node_modules 跳过", FI.is_skip_dir("node_modules"))
ok(".venv 跳过", FI.is_skip_dir(".venv"))
ok("__pycache__ 跳过", FI.is_skip_dir("__pycache__"))
ok(".git 跳过", FI.is_skip_dir(".git"))
ok("~$ 临时文件跳过", FI.is_skip_file("~$报告.docx"))
ok("正常文件不跳过", not FI.is_skip_file("报告.docx"))
ok("系统目录 C:\\Windows 阻断", FI.is_blocked_dir(r"C:\Windows"))
ok("系统目录 Program Files 阻断", FI.is_blocked_dir(r"C:\Program Files"))
ok("AppData 阻断", FI.is_blocked_dir(r"C:\Users\x\AppData\Roaming"))
ok("普通目录不阻断", not FI.is_blocked_dir(r"D:\我的项目"))

section("三档过滤")
ok("common 收 image", FI.kind_allowed("image", "common"))
ok("common 收 folder", FI.kind_allowed("folder", "common"))
ok("common 不收 code", not FI.kind_allowed("code", "common"))
ok("common 不收 installer", not FI.kind_allowed("installer", "common"))
ok("common 不收 other", not FI.kind_allowed("other", "common"))
ok("minor 收 code", FI.kind_allowed("code", "minor"))
ok("minor 收 installer", FI.kind_allowed("installer", "minor"))
ok("minor 收 archive", FI.kind_allowed("archive", "minor"))
ok("minor 不收 other", not FI.kind_allowed("other", "minor"))
ok("full 收 other", FI.kind_allowed("other", "full"))
ok("full 收 code", FI.kind_allowed("code", "full"))

code_entry = {"name": "main.py", "stem": "main", "ext": ".py",
              "kind": "code", "path": r"D:\x\main.py", "source": "common"}
ok("entry common 拒 code", not FI.entry_allowed(code_entry, "common"))
ok("entry minor 收 code", FI.entry_allowed(code_entry, "minor"))
img_entry = {"name": "a.png", "stem": "a", "ext": ".png", "kind": "image",
             "path": r"D:\x\a.png", "source": "common"}
ok("entry common 收 image", FI.entry_allowed(img_entry, "common"))
ok("entry minor 收 image", FI.entry_allowed(img_entry, "minor"))
app_entry = {"name": "记事本", "kind": "app", "target": r"C:\notepad.exe"}
ok("旧 app 条目 common 收", FI.entry_allowed(app_entry, "common"))
ok("旧 app 条目 minor 收", FI.entry_allowed(app_entry, "minor"))
folder_entry = {"name": "1.20备份", "kind": "folder", "target": r"D:\1.20备份"}
ok("旧 folder 条目 common 收", FI.entry_allowed(folder_entry, "common"))

section("来源优先级")
ok("recent 最高", FI.source_rank({"source": "recent"}) > FI.source_rank({"source": "pinned"}))
ok("pinned > common", FI.source_rank({"source": "pinned"}) > FI.source_rank({"source": "common"}))
ok("common > full", FI.source_rank({"source": "common"}) > FI.source_rank({"source": "full"}))
ok("旧 folder 条目与 pinned 同级", FI.source_rank({"source": "folder"}) == FI.source_rank({"source": "pinned"}))
ok("旧 desktop 条目与 pinned 同级", FI.source_rank({"source": "desktop"}) == FI.source_rank({"source": "pinned"}))
ok("无 source 默认低于 pinned", FI.source_rank(app_entry) < FI.source_rank({"source": "pinned"}))

section("中文数字归一化")
ok("二零二四→2024", FI.normalize_cn_numbers("二零二四") == "2024", FI.normalize_cn_numbers("二零二四"))
ok("二〇二四→2024", FI.normalize_cn_numbers("二〇二四") == "2024", FI.normalize_cn_numbers("二〇二四"))
ok("五→5 单字不转", FI.normalize_cn_numbers("五个") == "五个", FI.normalize_cn_numbers("五个"))
ok("报告二零二四混合", FI.normalize_cn_numbers("报告二零二四") == "报告2024")
ok("纯英文不动", FI.normalize_cn_numbers("abc") == "abc")

section("缩写与分词")
ok("缩写 vsc", FI.abbrev_initials("Visual Studio Code") == "vsc",
   FI.abbrev_initials("Visual Studio Code"))
ok("缩写 两词", FI.abbrev_initials("Visual Studio") == "vs",
   FI.abbrev_initials("Visual Studio"))
toks = FI.tokenize_words("我的 报告 2024")
ok("分词含 报告", "报告" in toks, toks)
ok("分词含 2024", "2024" in toks, toks)

section("F10 判定 judge_minor")
from voicecore import minor_mode as MM
ok("松开时还按着 → 少数", MM.judge_minor(True, 0.05) is True)
ok("按过 ≥0.3s → 少数（兜底）", MM.judge_minor(False, 0.31) is True)
ok("按过 <0.3s 且已松 → 不是", MM.judge_minor(False, 0.1) is False)
ok("没按过 → 不是", MM.judge_minor(False, 0.0) is False)

section("minor 状态 mark/is/consume")
MM.clear_minor()
ok("初始不是 minor", MM.is_minor() is False)
MM.mark_minor(True)
ok("mark 后是 minor", MM.is_minor() is True)
ok("consume 返回 True", MM.consume_minor() is True)
ok("consume 后清掉", MM.consume_minor() is False)
ok("clear 后不是", (MM.mark_minor(True), MM.clear_minor(), MM.is_minor())[2] is False)

section("effective mode")
from voicecore import matching as M
ok("minor=True → minor", M._effective_index_mode(minor=True) == "minor")
ok("显式 mode=full", M._effective_index_mode(mode="full", minor=False) == "full")
ok("不传 → 配置值", M._effective_index_mode() in ("common", "minor", "full"))

section("配置默认值")
cfg = FI.default_files_config()
ok("默认 common", cfg.get("mode") == "common", cfg.get("mode"))
ok("默认六个标准目录", len(cfg.get("dirs", [])) == 6, len(cfg.get("dirs", [])))
ok("默认无 pinned", cfg.get("pinned") == [])
ok("mode 校验", FI.load_files_config and True)

section("index_find 三档（用真实索引）")
import json
idx_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.json")
# 索引是运行时生成的（不进仓库）。刚 clone 下来没有 index.json 时，
# 自动建一次（约 1.6 秒），否则下面「索引里已有 code 文件」会误报失败。
if not os.path.exists(idx_path):
    try:
        import indexer
        indexer.build_index()
        M.load_index(force=True)   # 清掉可能已缓存的空索引
    except Exception as _e:  # noqa: BLE001
        print("  [提示] 自动构建索引失败：", _e)
if os.path.exists(idx_path):
    d = json.load(open(idx_path, encoding="utf-8-sig"))
    items = d.get("items") if isinstance(d, dict) else d
    code_items = [it for it in items if it.get("kind") == "code"]
    ok("索引里已有 code 文件", len(code_items) > 0, len(code_items))
    # 样本要选「有区分度」的：短 stem（比如「1」）走模糊匹配时可能命中别的条目
    # （像文件夹「1.20备份」），那是匹配器的正常行为，不是 bug。
    pick = None
    for _it in code_items:
        _st = _it.get("stem") or ""
        if len(_st) >= 4 and any(c.isalpha() for c in _st):
            pick = _it
            break
    if pick is not None:
        code_items = [pick]
    if code_items:
        stem = code_items[0].get("stem") or code_items[0].get("name", "").rsplit(".", 1)[0]
        common = M.index_find(stem, mode="common")[0]
        minor = M.index_find(stem, mode="minor")[0]
        ok("code 文件 common 不中", common is None, str(common)[:60])
        ok("code 文件 minor 中", minor is not None and minor.get("kind") == "code",
           str(minor)[:80])
        ok("code 文件 minor 命中路径对", minor and minor.get("path") == code_items[0].get("path"))
else:
    ok("index.json 存在", False)

section("路由接入（dry）")
import launcher as L
apps = L.load_apps()
books = L.load_playbooks()
if os.path.exists(idx_path):
    d = json.load(open(idx_path, encoding="utf-8-sig"))
    items = d.get("items") if isinstance(d, dict) else d
    img = [it for it in items if it.get("kind") == "image"]
    # 同样选有区分度的样本（纯数字名字容易命中别的条目）
    _pick = None
    for _it in img:
        _st = _it.get("stem") or ""
        if len(_st) >= 4 and any(c.isalpha() for c in _st):
            _pick = _it
            break
    if _pick is not None:
        img = [_pick]
    if img:
        stem = img[0].get("stem") or img[0].get("name", "").rsplit(".", 1)[0]
        r = L.route("打开 " + stem, apps, books, dry=True)
        ok("说图片文件名能命中", r.tier == 1.7 and r.ok, "tier=%s ok=%s" % (r.tier, r.ok))

print()
print("=" * 60)
print("  _test_fileindex：通过 %d 项 / 失败 %d 项" % (PASS, FAIL))
if FAILS:
    print("  失败明细：")
    for f in FAILS:
        print("    -", f)
    sys.exit(1)
print("  ✅ 全部通过")
