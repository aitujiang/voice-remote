# -*- coding: utf-8 -*-
"""voicecore.settings（配置管理层）验收测试。

覆盖：
  · SCHEMA 结构正确、分组完整
  · load_all / get / schema / groups 结构正确
  · **每个 schema 项都能 get 到值（不能有死条目）**
  · set_value 各类校验（成功 / 类型错 / 超范围 / 枚举错 / 只读 / 未知键）
  · reset（单项 / 全部）
  · 原子写入：改完文件仍是合法 JSON、注释键保留、应用条数不变、无 BOM
  · BOM 兼容：带 BOM 的 apps.json 能正确读
  · effective 返回正确的生效方式
  · list_apps / list_playbooks
  · apply 热重载钩子

**绝不修改真实的 apps.json**：
所有写操作都在 tempfile.mkdtemp() 出来的临时目录里进行（先复制一份 apps.json），
测试结束自动删除。真实文件全程只读。
"""

import json
import os
import shutil
import sys
import tempfile

from voicecore import settings as S
from voicecore.result import Result

PASSED, FAILED = [], []
BAR = "=" * 72

REAL_DIR = os.path.dirname(os.path.abspath(__file__))


def check(label, cond, detail=""):
    if cond:
        PASSED.append(label)
    else:
        FAILED.append(f"{label}  {detail}")


def _type_ok(t, v):
    """判断值是否符合 schema 声明的类型。"""
    if t == "int":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "float":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if t == "bool":
        return isinstance(v, bool)
    if t == "list":
        return isinstance(v, list)
    return isinstance(v, str)


def section(title):
    print()
    print(BAR)
    print(title)
    print(BAR)


# ======================================================================
# 准备临时沙箱：复制真实配置到临时目录，之后所有写操作都落在那里
# ======================================================================

TMP = tempfile.mkdtemp(prefix="settings_test_")
for _f in ("apps.json", "playbooks.json"):
    _src = os.path.join(REAL_DIR, _f)
    if os.path.isfile(_src):
        shutil.copy2(_src, os.path.join(TMP, _f))

# 记下真实 apps.json 的哈希，最后确认没被动过
import hashlib  # noqa: E402


def _hash(path):
    if not os.path.isfile(path):
        return ""
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


REAL_APPS_HASH = _hash(os.path.join(REAL_DIR, "apps.json"))
REAL_PB_HASH = _hash(os.path.join(REAL_DIR, "playbooks.json"))

# 切到沙箱
S.set_root(TMP)
print(f"    沙箱目录：{TMP}")
print(f"    真实 apps.json 哈希：{REAL_APPS_HASH[:16]}…")


# ======================================================================
section("① SCHEMA / groups / schema 结构")
# ======================================================================

print(f"    SCHEMA 项数：{len(S.SCHEMA)}")
check("[①] SCHEMA 非空", len(S.SCHEMA) > 0)
check("[①] SCHEMA 项数 >= 20", len(S.SCHEMA) >= 20, f"实际 {len(S.SCHEMA)}")

keys = [i["key"] for i in S.SCHEMA]
check("[①] key 全局唯一", len(set(keys)) == len(keys),
      f"重复：{[k for k in keys if keys.count(k) > 1]}")
check("[①] key 都是点分小写形式",
      all(k == k.lower() and "." in k for k in keys),
      f"异常：{[k for k in keys if not (k == k.lower() and '.' in k)]}")

# 必需字段齐全
REQUIRED_FIELDS = ("key", "label", "group", "type", "options", "default",
                   "min", "max", "restart", "reload", "help", "storage")
for item in S.SCHEMA:
    missing = [f for f in REQUIRED_FIELDS if f not in item]
    check(f"[①] {item['key']} 元数据字段齐全", not missing, f"缺 {missing}")
    check(f"[①] {item['key']} 有 label", bool(item["label"]),
          f"实际 {item['label']!r}")
    check(f"[①] {item['key']} 有 help 说明", bool(item["help"]))
    check(f"[①] {item['key']} 有 storage", bool(item["storage"]))
    check(f"[①] {item['key']} type 合法",
          item["type"] in ("enum", "int", "float", "bool", "str", "path", "list"),
          f"实际 {item['type']!r}")
    # enum 必须有 options
    if item["type"] == "enum":
        check(f"[①] {item['key']} enum 有 options",
              bool(item["options"]), f"实际 {item['options']!r}")
        check(f"[①] {item['key']} default 在 options 里",
              item["default"] in (item["options"] or []),
              f"default={item['default']!r} options={item['options']}")
    # 数字必须有合理 min/max
    if item["type"] == "int":
        check(f"[①] {item['key']} int 有 min/max",
              item["min"] is not None and item["max"] is not None,
              f"min={item['min']} max={item['max']}")
    # restart 与 reload 不能同时为真
    check(f"[①] {item['key']} restart/reload 不冲突",
          not (item["restart"] and item["reload"]),
          f"restart={item['restart']} reload={item['reload']}")

# --- groups
gs = S.groups()
print(f"    分组：{gs}")
check("[①] groups 返回 list", isinstance(gs, list))
check("[①] groups 非空", len(gs) > 0)
check("[①] 分组无重复", len(set(gs)) == len(gs))
check("[①] 分组覆盖 SCHEMA 里所有 group",
      {i["group"] for i in S.SCHEMA} <= set(gs),
      f"漏了：{ {i['group'] for i in S.SCHEMA} - set(gs)}")
check("[①] 分组顺序稳定（含语音/网络等）",
      "语音" in gs and "网络" in gs, f"实际 {gs}")

# --- schema() 筛选
all_items = S.schema()
check("[①] schema() 无参返回全部", len(all_items) == len(S.SCHEMA))
g0 = gs[0]
sub = S.schema(g0)
print(f"    schema({g0!r}) -> {len(sub)} 项")
check("[①] schema(group) 只返回该组",
      all(i["group"] == g0 for i in sub), f"实际 {[i['group'] for i in sub]}")
check("[①] schema(group) 项数正确",
      len(sub) == sum(1 for i in S.SCHEMA if i["group"] == g0))
check("[①] schema(不存在组) 返回空列表", S.schema("没这个组") == [])
check("[①] schema() 返回副本（改它不影响内部）",
      (lambda: (all_items[0].__setitem__("label", "改过"),
                S.schema()[0]["label"] != "改过")[1])())

# --- 必须覆盖的配置项都在
MUST_HAVE = {
    "whisper.size", "whisper.model_path", "mic.mode", "mic.silence",
    "mic.highpass", "whisper.vad", "hotkey.hold", "hotkey.exit",
    "launch.activate_only", "launch.prelaunch", "launch.edge_exe",
    "launch.timeout",
    "volume.safe", "volume.limit",
    "net.http_port", "net.ws_port", "net.esp32_port", "net.udp_port",
    "net.token", "net.free_text",
    "log.level", "log.dir",
}
missing = MUST_HAVE - set(keys)
print(f"    任务要求的配置项：{len(MUST_HAVE)} 个，缺：{missing or '无'}")
check("[①] 任务要求的配置项全部覆盖", not missing, f"缺 {missing}")

# 验证 storage 真的指向存在的配置
for item in S.SCHEMA:
    file, segs = item["storage"].split(":")[0], item["storage"].split(":")[1:]
    if file == "const":
        check(f"[①] {item['key']} const 存储合法", len(segs) == 1)
    else:
        check(f"[①] {item['key']} storage 指向已知文件",
              file in ("apps.json", "playbooks.json", "_lan_token.txt",
                       "runtime_settings.json"),
              f"实际 {file!r}")


# ======================================================================
section("② load_all / get —— 不能有死条目")
# ======================================================================

allv = S.load_all()
print(f"    load_all() 返回 {len(allv)} 项")
check("[②] load_all 返回 dict", isinstance(allv, dict))
check("[②] load_all 覆盖所有 schema 项",
      set(allv) == set(keys), f"差异：{set(allv) ^ set(keys)}")

for item in S.SCHEMA:
    k = item["key"]
    v = S.get(k, "__MISSING__")
    check(f"[②] {k} 能 get 到值（非死条目）", v != "__MISSING__")
    check(f"[②] {k} 的 get 与 load_all 一致", v == allv.get(k),
          f"get={v!r} load_all={allv.get(k)!r}")
    check(f"[②] {k} 的取值类型与 schema 一致",
          _type_ok(item["type"], v),
          f"type={item['type']} value={v!r} ({type(v).__name__})")

# --- get 的默认值行为
check("[②] get(未知key, default) 返回 default",
      S.get("不存在.key", "兜底") == "兜底")
check("[②] get(未知key) 返回 None", S.get("不存在.key") is None)

# 类型检查函数自身
check("[②] 类型检查函数自身正确",
      _type_ok("int", 1) and not _type_ok("int", True)
      and _type_ok("bool", True) and not _type_ok("bool", 1)
      and _type_ok("list", []) and _type_ok("str", "x"))

# --- 关键项的实际值
print(f"    whisper.size = {S.get('whisper.size')!r}")
check("[②] whisper.size 读到 'small'", S.get("whisper.size") == "small",
      f"实际 {S.get('whisper.size')!r}")
print(f"    volume.safe = {S.get('volume.safe')!r}")
check("[②] volume.safe 读到 50（代码常量）", S.get("volume.safe") == 50,
      f"实际 {S.get('volume.safe')!r}")
check("[②] net.http_port 读到 8765", S.get("net.http_port") == 8765,
      f"实际 {S.get('net.http_port')!r}")
check("[②] net.esp32_port 读到 8767", S.get("net.esp32_port") == 8767,
      f"实际 {S.get('net.esp32_port')!r}")
check("[②] net.udp_port 读到 8768", S.get("net.udp_port") == 8768,
      f"实际 {S.get('net.udp_port')!r}")
check("[②] launch.prelaunch 是 list", isinstance(S.get("launch.prelaunch"), list))
check("[②] whisper.vad 是 bool", isinstance(S.get("whisper.vad"), bool))


# ======================================================================
section("③ set_value 校验")
# ======================================================================

# --- 成功写入
r = S.set_value("whisper.size", "base")
print(f"    set whisper.size='base' -> {r!r}")
check("[③] 合法枚举写入成功", r.ok is True)
check("[③] 写入后 get 到新值", S.get("whisper.size") == "base",
      f"实际 {S.get('whisper.size')!r}")
check("[③] 成功结果 detail 带 effect",
      r.detail.get("effect") == "restart", f"实际 {r.detail}")
check("[③] 成功结果 detail 带 key", r.detail.get("key") == "whisper.size")

# --- 枚举错
r = S.set_value("whisper.size", "huge")
print(f"    枚举错 -> {r!r}")
check("[③] 枚举非法被拒", r.ok is False)
check("[③] 枚举错误码 SET_BAD_ENUM", r.code == S.SET_BAD_ENUM, f"实际 {r.code}")
check("[③] 枚举错误消息列出可选值",
      "tiny" in r.error and "small" in r.error, r.error)
check("[③] 枚举被拒后值没变", S.get("whisper.size") == "base",
      f"实际 {S.get('whisper.size')!r}")

# --- 类型错
for val, label in [("abc", "字符串"), (None, "None"), ({}, "dict"), ([], "list")]:
    r = S.set_value("mic.silence", val)
    print(f"    mic.silence={label} -> ok={r.ok} code={r.code}")
    check(f"[③] 类型错({label}) 被拒", r.ok is False, f"实际 {r!r}")
    check(f"[③] 类型错({label}) 码是 SET_BAD_TYPE",
          r.code == S.SET_BAD_TYPE, f"实际 {r.code!r}")

# --- 超范围（各端口 / 音量 / 超时）
for key, bad in [("net.http_port", 80), ("net.http_port", 70000),
                 ("volume.safe", -1), ("volume.safe", 200),
                 ("mic.silence", 0), ("launch.timeout", 0),
                 ("launch.timeout", 100), ("mic.highpass", -5)]:
    r = S.set_value(key, bad)
    print(f"    {key}={bad} -> ok={r.ok} code={r.code}")
    check(f"[③] {key}={bad} 超范围被拒", r.ok is False, f"实际 {r!r}")

# 边界值应该可以
r = S.set_value("net.http_port", 1024)
check("[③] 端口下边界 1024 可写（只读项除外）",
      r.ok is False and r.code == S.SET_READONLY,  # 端口是只读常量
      f"实际 {r!r}")

# 用可写项测范围边界
r = S.set_value("launch.timeout", 1)
check("[③] 超时下边界 1 可写", r.ok is True, f"实际 {r!r}")
r = S.set_value("launch.timeout", 60)
check("[③] 超时上边界 60 可写", r.ok is True, f"实际 {r!r}")
r = S.set_value("launch.timeout", 8)

# --- 只读项
for key in ("volume.safe", "volume.limit", "net.http_port", "net.ws_port",
            "net.esp32_port", "net.udp_port", "net.free_text"):
    r = S.set_value(key, 1)
    check(f"[③] 只读项 {key} 拒绝写入",
          r.ok is False and r.code == S.SET_READONLY, f"实际 {r!r}")

# --- 未知 key
r = S.set_value("不存在.key", 1)
check("[③] 未知 key 被拒",
      r.ok is False and r.code == S.SET_UNKNOWN_KEY, f"实际 {r!r}")

# --- 空字符串
r = S.set_value("hotkey.hold", "")
print(f"    空字符串 -> {r!r}")
check("[③] 空字符串被拒", r.ok is False and r.code == S.SET_EMPTY,
      f"实际 {r!r}")
r = S.set_value("hotkey.hold", "   ")
check("[③] 全空格字符串被拒", r.ok is False, f"实际 {r!r}")

# --- list 互转：字符串 → list
r = S.set_value("launch.prelaunch", "微信,QQ, 钉钉")
print(f"    list 互转 -> {S.get('launch.prelaunch')!r}")
check("[③] 逗号字符串转 list 成功", r.ok is True)
check("[③] list 内容正确（去空格）",
      S.get("launch.prelaunch") == ["微信", "QQ", "钉钉"],
      f"实际 {S.get('launch.prelaunch')!r}")

# 中文逗号也支持
r = S.set_value("launch.prelaunch", "微信，QQ")
check("[③] 中文逗号也能分隔",
      S.get("launch.prelaunch") == ["微信", "QQ"],
      f"实际 {S.get('launch.prelaunch')!r}")

# list → list
r = S.set_value("launch.prelaunch", ["A", "B"])
check("[③] 直接传 list 也能写", S.get("launch.prelaunch") == ["A", "B"],
      f"实际 {S.get('launch.prelaunch')!r}")

# 空 list 允许
r = S.set_value("launch.prelaunch", [])
check("[③] 空 list 可写", r.ok is True and S.get("launch.prelaunch") == [])

# --- bool 的宽松写法
for val, want in [("true", True), ("false", False), ("是", True), ("关", False),
                  (1, True), (0, False), (True, True), (False, False)]:
    r = S.set_value("whisper.vad", val)
    check(f"[③] bool 值 {val!r} 转成 {want}",
          r.ok and S.get("whisper.vad") is want,
          f"实际 {r!r} -> {S.get('whisper.vad')!r}")

# --- 数字字符串也能写 int
r = S.set_value("mic.silence", "150")
check("[③] 数字字符串可写 int", r.ok and S.get("mic.silence") == 150,
      f"实际 {r!r} -> {S.get('mic.silence')!r}")

# --- 路径不存在只警告不拒绝
r = S.set_value("launch.edge_exe", r"C:\这种路径肯定不存在\nope.exe")
print(f"    不存在的路径 -> ok={r.ok} warnings={r.detail.get('warnings')}")
check("[③] 路径不存在仍可保存（只警告）", r.ok is True, f"实际 {r!r}")
check("[③] 路径不存在返回 warning",
      bool(r.detail.get("warnings")), f"实际 {r.detail}")

# --- 输入值不被写入前就污染（校验失败不留痕）
before = S.get("mic.silence")
S.set_value("mic.silence", 999999)
check("[③] 校验失败时原值不变", S.get("mic.silence") == before,
      f"实际 {S.get('mic.silence')!r}")


# ======================================================================
section("④ 原子写入 / 注释键保留 / 无 BOM")
# ======================================================================

S.set_value("whisper.size", "medium")
apps_path = os.path.join(TMP, "apps.json")

# --- 文件仍是合法 JSON
try:
    with open(apps_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    ok_json = True
except Exception as e:  # pragma: no cover
    ok_json = False
    data = {}
    print(f"    !! JSON 解析失败：{e}")
check("[④] 写入后文件仍是合法 JSON", ok_json)

# --- 注释键保留
env = data.get("_环境", {})
check("[④] _环境 还在", isinstance(env, dict) and "_环境" in data)
check("[④] _说明 注释键保留", "_说明" in env, f"实际键 {list(env)}")
check("[④] _mic说明 注释键保留", "_mic说明" in env, f"实际键 {list(env)}")
check("[④] 顶层 _说明 保留", "_说明" in data)
check("[④] 顶层 _已废弃_抖音客户端 保留", "_已废弃_抖音客户端" in data)
check("[④] 顶层 _已废弃_B站客户端 保留", "_已废弃_B站客户端" in data)

# --- 应用条数没变
apps_before = len([k for k in data if not k.startswith("_")])
print(f"    应用条数：{apps_before}")
check("[④] 应用条数仍是 25", apps_before == 25, f"实际 {apps_before}")

# --- 值确实写进去了
check("[④] 写入的值生效", env.get("whisper_size") == "medium",
      f"实际 {env.get('whisper_size')!r}")

# --- UTF-8 无 BOM
with open(apps_path, "rb") as f:
    head = f.read(3)
print(f"    文件头三字节：{head!r}")
check("[④] 写入的文件没有 BOM", head != b"\xef\xbb\xbf", f"实际 {head!r}")
check("[④] 文件以 { 开头", head[:1] == b"{", f"实际 {head!r}")

# --- 中文没被转义成 \uXXXX
with open(apps_path, "r", encoding="utf-8") as f:
    raw = f.read()
check("[④] 中文未被转义（ensure_ascii=False）",
      "\\u5fae" not in raw and "微" in raw, "文件里找不到中文原文")

# --- 没有残留临时文件
leftover = [n for n in os.listdir(TMP) if n.startswith(".tmp_")]
print(f"    残留临时文件：{leftover or '无'}")
check("[④] 原子写入没留下临时文件", not leftover, f"实际 {leftover}")

# --- 多个值连续写都正确
for k, v in [("mic.silence", 200), ("mic.highpass", 100),
             ("hotkey.hold", "f10")]:
    S.set_value(k, v)
with open(apps_path, "r", encoding="utf-8") as f:
    d2 = json.load(f)
check("[④] 连续多次写入都正确",
      d2["_环境"]["mic_silence"] == 200
      and d2["_环境"]["mic_highpass"] == 100
      and d2["_环境"]["hold_key"] == "f10",
      f"实际 {d2['_环境']['mic_silence']}, {d2['_环境']['mic_highpass']}, "
      f"{d2['_环境']['hold_key']!r}")
check("[④] 连续写入后注释键仍在", "_说明" in d2["_环境"])

# --- 令牌文件（纯文本）写入
r = S.set_value("net.token", "my_secret_token")
print(f"    写 token -> {r!r}")
tok_path = os.path.join(TMP, "_lan_token.txt")
check("[④] token 写入成功", r.ok is True)
check("[④] token 文件已创建", os.path.isfile(tok_path))
if os.path.isfile(tok_path):
    with open(tok_path, "r", encoding="utf-8") as f:
        t = f.read()
    check("[④] token 内容正确", t.strip() == "my_secret_token",
          f"实际 {t!r}")
    with open(tok_path, "rb") as f:
        check("[④] token 文件无 BOM", f.read(3) != b"\xef\xbb\xbf")


# ======================================================================
section("⑤ BOM 兼容")
# ======================================================================

# 造一个带 BOM 的 apps.json
bom_dir = os.path.join(TMP, "bom_case")
os.makedirs(bom_dir, exist_ok=True)
with open(os.path.join(REAL_DIR, "apps.json"), "r", encoding="utf-8-sig") as f:
    original = json.load(f)
original["_环境"]["whisper_size"] = "tiny"
bom_path = os.path.join(bom_dir, "apps.json")
with open(bom_path, "w", encoding="utf-8-sig") as f:      # 写出带 BOM
    json.dump(original, f, ensure_ascii=False, indent=2)

with open(bom_path, "rb") as f:
    has_bom = f.read(3) == b"\xef\xbb\xbf"
print(f"    造出的文件带 BOM：{has_bom}")
check("[⑤] 测试文件确实带 BOM", has_bom)

# 切到 BOM 目录读
S.set_root(bom_dir)
try:
    v = S.get("whisper.size")
    print(f"    get(whisper.size) = {v!r}")
    check("[⑤] BOM 文件能正确读出值", v == "tiny", f"实际 {v!r}")
    check("[⑤] 读 BOM 文件时键名没带上 \\ufeff",
          "\ufeff" not in str(S.load_all().keys()), "键名被污染")
    # 读出来写回去，BOM 应该消失
    r = S.set_value("whisper.size", "base")
    check("[⑤] 改写 BOM 文件成功", r.ok is True, f"实际 {r!r}")
    with open(bom_path, "rb") as f:
        after = f.read(3)
    print(f"    改写后文件头：{after!r}")
    check("[⑤] 改写后 BOM 被去掉", after != b"\xef\xbb\xbf", f"实际 {after!r}")
    check("[⑤] 改写后值正确", S.get("whisper.size") == "base")
finally:
    S.set_root(TMP)

# --- 真实 apps.json 目前是否带 BOM（信息性，不影响结果）
with open(os.path.join(REAL_DIR, "apps.json"), "rb") as f:
    real_has_bom = f.read(3) == b"\xef\xbb\xbf"
print(f"    真实 apps.json 当前带 BOM：{real_has_bom}")


# ======================================================================
section("⑥ effective —— 生效方式")
# ======================================================================

for item in S.SCHEMA:
    k = item["key"]
    e = S.effective(k)
    if item["restart"]:
        want = "restart"
    elif item["reload"]:
        want = "reload"
    else:
        want = "now"
    print(f"    {k:26} -> {e}")
    check(f"[⑥] {k} 的 effective 是 {want}", e == want, f"实际 {e!r}")

check("[⑥] effective 未知 key 返回 'now'",
      S.effective("不存在.key") == "now")
check("[⑥] effective 只返回三种值之一",
      all(S.effective(i["key"]) in ("now", "reload", "restart")
          for i in S.SCHEMA))

# 抽查几个具体的
check("[⑥] whisper.size 需要重启",
      S.effective("whisper.size") == "restart")
check("[⑥] launch.timeout 需要重载",
      S.effective("launch.timeout") == "reload")
check("[⑥] log.level 需要重载", S.effective("log.level") == "reload")
check("[⑥] 有 restart 项", any(S.effective(i["key"]) == "restart"
                                for i in S.SCHEMA))
check("[⑥] 有 reload 项", any(S.effective(i["key"]) == "reload"
                               for i in S.SCHEMA))

# --- set_value 返回的 effect 与 effective 一致
r = S.set_value("log.level", "DEBUG")
check("[⑥] set_value 的 effect 与 effective 一致",
      r.detail.get("effect") == S.effective("log.level"),
      f"实际 {r.detail.get('effect')!r} vs {S.effective('log.level')!r}")


# ======================================================================
section("⑦ changed_keys / reset")
# ======================================================================

# 先把能改的都改成非默认值，再检查 changed_keys
S.set_value("whisper.size", "medium")
S.set_value("mic.silence", 333)
S.set_value("launch.prelaunch", ["X", "Y"])

ck = S.changed_keys()
print(f"    changed_keys -> {list(ck)}")
check("[⑦] changed_keys 返回 dict", isinstance(ck, dict))
check("[⑦] 改过的 whisper.size 出现在 changed_keys", "whisper.size" in ck,
      f"实际 {list(ck)}")
check("[⑦] changed_keys 带 default 和 current",
      ck["whisper.size"]["default"] == "small"
      and ck["whisper.size"]["current"] == "medium",
      f"实际 {ck.get('whisper.size')}")
check("[⑦] 改过的 mic.silence 出现", "mic.silence" in ck)
check("[⑦] 改过的 launch.prelaunch 出现", "launch.prelaunch" in ck)

# --- reset 单项
r = S.reset("whisper.size")
print(f"    reset('whisper.size') -> {r!r}")
check("[⑦] reset 单项成功", r.ok is True)
check("[⑦] reset 后回到默认值", S.get("whisper.size") == "small",
      f"实际 {S.get('whisper.size')!r}")
check("[⑦] reset 后不再出现在 changed_keys", "whisper.size" not in S.changed_keys())

# --- reset 只读项
r = S.reset("volume.safe")
check("[⑦] reset 只读项被拒", r.ok is False and r.code == S.SET_READONLY,
      f"实际 {r!r}")

# --- reset 未知 key
r = S.reset("不存在.key")
check("[⑦] reset 未知 key 被拒", r.ok is False, f"实际 {r!r}")

# --- reset 全部
r = S.reset()
print(f"    reset() 全部 -> ok={r.ok} 恢复了 {r.value} 项")
check("[⑦] reset() 全部成功", r.ok is True)
check("[⑦] reset() 报告恢复项数", r.value >= 1, f"实际 {r.value}")
check("[⑦] reset() 后 changed_keys 为空",
      not S.changed_keys(), f"仍有变化：{S.changed_keys()}")
check("[⑦] reset() 后 mic.silence 回默认", S.get("mic.silence") == 120,
      f"实际 {S.get('mic.silence')!r}")


# ======================================================================
section("⑧ list_apps / list_playbooks")
# ======================================================================

apps = S.list_apps()
print(f"    list_apps() -> {len(apps)} 个应用")
check("[⑧] list_apps 返回 25 个", len(apps) == 25, f"实际 {len(apps)}")
check("[⑧] list_apps 每项是 dict", all(isinstance(a, dict) for a in apps))
check("[⑧] list_apps 项有 name", all("name" in a for a in apps))
check("[⑧] list_apps 不含 _ 开头的注释键",
      not any(a["name"].startswith("_") for a in apps))
if apps:
    print(f"    示例：{apps[0]}")
    check("[⑧] list_apps 项有 aliases", "aliases" in apps[0])
    check("[⑧] list_apps 项有 has_search", "has_search" in apps[0])

# 找一个配了 search 的应用
with_search = [a for a in apps if a["has_search"]]
print(f"    配了 search 的应用：{[a['name'] for a in with_search]}")
check("[⑧] 至少有一个应用配了 search", bool(with_search))
if with_search:
    check("[⑧] 配了 search 的有分类",
          bool(with_search[0]["search_categories"]),
          f"实际 {with_search[0]}")

books = S.list_playbooks()
print(f"    list_playbooks() -> {len(books)} 个剧本")
check("[⑧] list_playbooks 非空", len(books) > 0)
check("[⑧] list_playbooks 项有 name/triggers/steps",
      all(all(k in b for k in ("name", "triggers", "steps")) for b in books))
check("[⑧] list_playbooks 不含注释键",
      not any(b["name"].startswith("_") for b in books))
check("[⑧] 剧本「写字」存在",
      any(b["name"] == "写字" for b in books), f"实际 {[b['name'] for b in books]}")


# ======================================================================
section("⑨ apply 热重载钩子")
# ======================================================================

# --- 需要重启的项：返回 applied=False 和提示
r = S.apply("whisper.size")
print(f"    apply('whisper.size') -> {r!r}")
check("[⑨] 需重启项 apply 返回成功但不假装已应用",
      r.ok is True and r.detail.get("applied") is False, f"实际 {r!r}")
check("[⑨] 需重启项 apply 带 note 提示", bool(r.detail.get("note")),
      f"实际 {r.detail}")

# --- 日志级别：能直接应用到运行时
r = S.apply("log.level")
print(f"    apply('log.level') -> {r!r}")
check("[⑨] 日志级别 apply 成功", r.ok is True, f"实际 {r!r}")
check("[⑨] 日志级别 apply 标记 applied=True",
      r.detail.get("applied") is True, f"实际 {r.detail}")

# 真的改到了运行时吗？检查 logging 根级别
import logging  # noqa: E402
lg = logging.getLogger("voice")
print(f"    voice logger 级别：{logging.getLevelName(lg.level)}")
check("[⑨] 日志级别真的作用到 logger",
      lg.level in (logging.DEBUG, logging.INFO, logging.WARNING,
                   logging.ERROR), f"实际 {lg.level}")

# --- 未知 key
r = S.apply("不存在.key")
check("[⑨] apply 未知 key 被拒", r.ok is False, f"实际 {r!r}")

# --- 只读的音量上限：apply 应返回 restart 提示而不是真的改
r = S.apply("volume.limit")
check("[⑨] apply 只读上限不崩", isinstance(r, Result), f"实际 {r!r}")


# ======================================================================
section("⑩ 全局约束：真实配置未被修改")
# ======================================================================

now_apps = _hash(os.path.join(REAL_DIR, "apps.json"))
now_pb = _hash(os.path.join(REAL_DIR, "playbooks.json"))
print(f"    真实 apps.json  ：{REAL_APPS_HASH[:16]}… -> {now_apps[:16]}…")
print(f"    真实 playbooks  ：{REAL_PB_HASH[:16]}… -> {now_pb[:16]}…")
check("[⑩] 真实 apps.json 一个字节都没变", now_apps == REAL_APPS_HASH,
      "文件被修改了！")
check("[⑩] 真实 playbooks.json 一个字节都没变", now_pb == REAL_PB_HASH,
      "文件被修改了！")
check("[⑩] 测试确实用的是临时目录", TMP != REAL_DIR and os.path.isdir(TMP))

# 清理沙箱
shutil.rmtree(TMP, ignore_errors=True)
S.reset_root()
check("[⑩] 沙箱目录已清理", not os.path.isdir(TMP))
check("[⑩] reset_root 后指向真实目录",
      S._base() == os.path.abspath(REAL_DIR))


# ======================================================================
# 汇总
# ======================================================================
print()
print(BAR)
print(f"通过 {len(PASSED)} 项 / 失败 {len(FAILED)} 项")
if FAILED:
    print("失败明细：")
    for f in FAILED:
        print(f"  XX {f}")
    print(BAR)
    sys.exit(1)
print("全部通过 ✔")
print(BAR)
