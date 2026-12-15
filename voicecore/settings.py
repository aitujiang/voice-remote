# -*- coding: utf-8 -*-
"""voicecore.settings —— 统一配置管理层

===============================================================================
为什么需要这一层
===============================================================================

项目里的「配置」现在散在四个地方：

  ① apps.json 的 ``_环境``        —— 全局设置（edge_exe / whisper_size / mic_* ...）
  ② apps.json 顶层非 ``_`` 键     —— 25 个应用配置（每个应用里有 search 模板）
  ③ playbooks.json                —— 剧本
  ④ 代码常量                       —— SAFE_VOLUME=50、端口 8765/8766/8767/8768
  ⑤ ``_lan_token.txt``            —— 局域网访问口令

做设置界面时，UI 不能「知道每个设置住哪个文件、是什么类型、改了要不要重启」。
所以本模块把这些知识**集中成数据**（SCHEMA），对外只暴露 8 个函数：

    load_all()      get(key)        set_value(key, value)   reset(key)
    schema(group)   groups()        changed_keys()          effective(key)

UI 拿到 ``schema()`` 就能自动渲染出表单；拿到 ``effective()`` 就知道
该提示「立即生效」「重载配置」还是「需要重启」。

===============================================================================
存储位置（storage）约定
===============================================================================

storage 用 ``文件:路径段:...`` 表示一个点：

    "apps.json:_环境:whisper_size"   → apps.json["_环境"]["whisper_size"]
    "playbooks.json:保存:triggers:0" → playbooks.json["保存"]["triggers"][0]
    "_lan_token.txt"                 → 纯文本文件（整份内容就是值）
    "const:SAFE_VOLUME"              → 代码常量，**只读**（set_value 只返回提示）

===============================================================================
写文件的三条硬要求
===============================================================================

1. **原子写**：先写同目录临时文件，再 ``os.replace`` 覆盖。中途断电不会留下半截 JSON。
2. **保留注释键**：``_说明`` / ``_备注`` 这些下划线开头的键原样保留（它们是人写的中文说明）。
3. **UTF-8 无 BOM**：读用 ``utf-8-sig``（兼容别人用 PowerShell 写出的 BOM 文件），
   写用 ``utf-8`` 且不加 BOM。BOM 是个真实踩过的坑——带 BOM 读出来第一个键会变成
   ``"\\ufeff_说明"``，于是整个配置莫名其妙「多了一项、少了一项」。

===============================================================================
用法
===============================================================================

    from voicecore import settings

    for g in settings.groups():
        for item in settings.schema(g):
            print(item["label"], settings.get(item["key"]))

    r = settings.set_value("whisper.size", "base")
    if r.ok:
        print(r.detail["effect"])       # "restart"
    else:
        print(r.error)                  # 为什么被拒
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict, List, Optional

from voicecore.result import Result

__all__ = [
    "SCHEMA", "GROUPS",
    "load_all", "get", "set_value", "reset",
    "schema", "groups", "changed_keys", "effective", "apply",
    "list_apps", "list_playbooks", "validate",
    # 错误码
    "SET_UNKNOWN_KEY", "SET_BAD_TYPE", "SET_OUT_OF_RANGE", "SET_BAD_ENUM",
    "SET_EMPTY", "SET_NO_QUERY", "SET_READONLY", "SET_BAD_PATH", "SET_IO_ERROR",
]

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 允许测试注入不同的根目录（测试用临时目录，绝不改真实配置）
_ROOT = {"base": BASE_DIR}

# ================================================================ 错误码

SET_UNKNOWN_KEY = "SET_UNKNOWN_KEY"      # 没有这个配置项
SET_BAD_TYPE = "SET_BAD_TYPE"            # 类型不对（"abc" 给 int）
SET_OUT_OF_RANGE = "SET_OUT_OF_RANGE"    # 超出 min/max
SET_BAD_ENUM = "SET_BAD_ENUM"            # 不在 options 里
SET_EMPTY = "SET_EMPTY"                  # str 为空
SET_NO_QUERY = "SET_NO_QUERY"            # 搜索模板缺 {query}
SET_READONLY = "SET_READONLY"            # 只读项（代码常量）
SET_BAD_PATH = "SET_BAD_PATH"            # 路径不存在（只警告，不拒绝）
SET_IO_ERROR = "SET_IO_ERROR"            # 读写文件失败


# ================================================================ 路径工具

def _base() -> str:
    return _ROOT["base"]


def _path(rel: str) -> str:
    return os.path.join(_base(), rel)


def set_root(path: str):
    """把配置根目录指到别处（**仅测试用**，指向临时目录）。

    测试必须调这个，否则会改到真实 apps.json。
    """
    _ROOT["base"] = os.path.abspath(path)


def reset_root():
    _ROOT["base"] = BASE_DIR


# ================================================================ JSON 读写

def _read_json(rel: str) -> dict:
    """读 JSON。用 utf-8-sig 兼容 BOM；不存在返回空 dict。"""
    p = _path(rel)
    if not os.path.isfile(p):
        return {}
    with open(p, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _write_json_atomic(rel: str, data: dict) -> None:
    """原子写 JSON：临时文件 + os.replace，UTF-8 无 BOM。

    ensure_ascii=False 保持中文可读；indent=2 与现有文件风格一致。
    """
    p = _path(rel)
    parent = os.path.dirname(p) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)          # 原子替换
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_text_atomic(rel: str, text: str) -> None:
    """原子写纯文本（令牌文件用），UTF-8 无 BOM。"""
    p = _path(rel)
    parent = os.path.dirname(p) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".tmp_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_text(rel: str) -> str:
    p = _path(rel)
    if not os.path.isfile(p):
        return ""
    with open(p, "r", encoding="utf-8-sig") as f:
        return f.read()


# ================================================================ 代码常量读取
# 代码常量不写在 json 里，而是从模块里读出来（只读）。
# 这里用「尽量读、读不到就用默认值」的方式，避免 settings 强依赖这些模块——
# 否则任何一个小模块改动都会让设置界面打不开。

def _const_snapshot() -> dict:
    """读一遍代码常量当前值。读不到就用已知默认值兜底。"""
    out = {
        "SAFE_VOLUME": 50,
        "音量上限": 100,
        "HTTP端口": 8765,
        "WS端口": 8766,
        "ESP32端口": 8767,
        "UDP端口": 8768,
        "日志级别": "INFO",
        "日志目录": "logs",
    }
    # SAFE_VOLUME
    try:
        from voicecore.safety import SAFE_VOLUME
        out["SAFE_VOLUME"] = int(SAFE_VOLUME)
    except Exception:                                       # noqa: BLE001
        pass
    # 音量上限：从能力表里读
    try:
        from voicecore import capabilities
        if len(capabilities.CAPS) == 0:
            capabilities._init_capabilities()
        vol = capabilities.CAPS.get("音量")
        if vol is not None and vol.level is not None:
            out["音量上限"] = int(vol.limit)
    except Exception:                                       # noqa: BLE001
        pass
    # 端口：读各模块的 argparse 默认值不可靠，这里读模块级常量
    for key, mod_name, attr, guess in [
        ("HTTP端口", "lan_voice", "_DEFAULT_PORT", 8765),
        ("WS端口", "lan_voice", "_DEFAULT_WS_PORT", 8766),
        ("ESP32端口", "voicecore.esp_bridge", "DEFAULT_PORT", 8767),
        ("UDP端口", "voicecore.triggers", "DEFAULT_UDP_PORT", 8768),
    ]:
        try:
            import importlib
            m = importlib.import_module(mod_name)
            if hasattr(m, attr):
                out[key] = int(getattr(m, attr))
            else:
                out[key] = guess
        except Exception:                                   # noqa: BLE001
            out[key] = guess
    return out


# ================================================================ SCHEMA

def _item(key, label, group, type_, default, storage, *,
          options=None, min=None, max=None, restart=False, reload=False,
          help="", readonly=False, must_have_query=False):
    return {
        "key": key,
        "label": label,
        "group": group,
        "type": type_,
        "options": list(options) if options else None,
        "default": default,
        "min": min,
        "max": max,
        "restart": bool(restart),
        "reload": bool(reload),
        "help": help,
        "storage": storage,
        "readonly": bool(readonly),
        "must_have_query": bool(must_have_query),
    }


#: 每个配置项的元数据。UI 直接按这个渲染表单，不要再写死。
SCHEMA: List[dict] = [
    # ---------------- 语音（whisper / 麦克风） ----------------
    _item("whisper.size", "识别模型", "语音", "enum", "small",
          "apps.json:_环境:whisper_size",
          options=["tiny", "base", "small", "medium", "large-v3"],
          restart=True,
          help="tiny/base 快但准确率低，small 平衡，medium/large 慢但准。改后需重启"),
    _item("whisper.model_path", "识别模型目录", "语音", "path", "",
          "apps.json:_环境:whisper_model_path",
          restart=True,
          help="本地模型缓存目录；留空则用默认缓存位置。模型会从网络下载到此处"),
    _item("whisper.vad", "静音检测(VAD)", "语音", "bool", False,
          "apps.json:_环境:whisper_vad",
          restart=True,
          help="开启后按语音活动切分，减少把静音送去识别；对慢速环境更稳"),
    _item("mic.mode", "麦克风选择方式", "语音", "enum", "system",
          "apps.json:_环境:mic_mode",
          options=["system", "name", "index"],
          restart=True,
          help="system=跟随系统默认设备（推荐，插拔自动生效）；"
               "name=按名字匹配；index=按设备编号（**不推荐**，编号会随插拔重排）"),
    _item("mic.silence", "静音判定阈值", "语音", "int", 120,
          "apps.json:_环境:mic_silence",
          min=1, max=32767, restart=True,
          help="录音振幅低于此值视为静音。太小会一直录停不下来，太大会截掉说话"),
    _item("mic.highpass", "高通滤波(Hz)", "语音", "int", 0,
          "apps.json:_环境:mic_highpass",
          min=0, max=2000, restart=True,
          help="滤掉低频嗡嗡声（风扇/空调）。0=关闭；常见值 80~150"),

    # ---------------- 热键 ----------------
    _item("hotkey.hold", "按住说话键", "热键", "str", "f9",
          "apps.json:_环境:hold_key",
          restart=True,
          help="按住这个键开始说话，松开结束。如 f9 / ctrl+space"),
    _item("hotkey.exit", "退出键", "热键", "str", "f12",
          "apps.json:_环境:exit_key",
          restart=True,
          help="按一下退出助手。如 f12"),

    # ---------------- 启动行为 ----------------
    _item("launch.timeout", "默认等待超时(秒)", "启动", "int", 8,
          "apps.json:_环境:默认超时秒",
          min=1, max=60, reload=True,
          help="启动应用后最多等多久才判定失败。太短会误判，太长大卡顿"),
    _item("launch.edge_exe", "Edge 浏览器路径", "启动", "path",
          r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
          "apps.json:_环境:edge_exe",
          restart=True,
          help="用于打开网页类应用。路径不存在时会用系统默认浏览器兜底"),
    _item("launch.prelaunch", "预启动应用", "启动", "list",
          ["微信", "QQ", "夸克", "剪映"],
          "apps.json:_环境:prelaunch",
          reload=True,
          help="启动助手时后台预开的程序，逗号分隔。让首次语音打开更快"),
    _item("launch.activate_only", "只激活不启动", "启动", "list",
          ["微信", "QQ", "夸克", "Weixin", "WeChat", "剪映", "剪映专业版",
           "JianyingPro"],
          "apps.json:_环境:activate_only",
          reload=True,
          help="这些程序只切窗口、不重新启动（避免多开）。逗号分隔"),

    # ---------------- 音量（代码常量，只读） ----------------
    _item("volume.safe", "急停安全音量", "音量", "int", 50,
          "const:SAFE_VOLUME", min=0, max=100, readonly=True,
          help="急停/归零时把音量设回这个值。这是代码常量，只能看不能改"),
    _item("volume.limit", "音量上限", "音量", "int", 100,
          "const:音量上限", min=0, max=100, readonly=True,
          help="任何音量操作都不会超过这个上限（借鉴郊狼的 limit 设计）"),

    # ---------------- 网络 ----------------
    _item("net.http_port", "HTTP 端口", "网络", "int", 8765,
          "const:HTTP端口", min=1024, max=65535, restart=True, readonly=True,
          help="局域网网页/语音接口端口。改了要重启 lan_voice"),
    _item("net.ws_port", "WebSocket 端口", "网络", "int", 8766,
          "const:WS端口", min=1024, max=65535, restart=True, readonly=True,
          help="网页实时通道端口"),
    _item("net.esp32_port", "ESP32 端口", "网络", "int", 8767,
          "const:ESP32端口", min=1024, max=65535, restart=True, readonly=True,
          help="单片机专用明文端口（单片机做不了 TLS 证书校验）"),
    _item("net.udp_port", "UDP 触发端口", "网络", "int", 8768,
          "const:UDP端口", min=1024, max=65535, restart=True, readonly=True,
          help="硬件按钮/串口触发的 UDP 监听端口"),
    _item("net.token", "访问口令", "网络", "str", "voice",
          "_lan_token.txt", reload=True,
          help="局域网设备访问用的口令（_lan_token.txt）。改后已连接设备需重新认证"),
    _item("net.free_text", "自由文本模式", "网络", "bool", False,
          "const:free_text", reload=True, readonly=True,
          help="开=允许局域网发任意一句话走模糊匹配；关=只接受白名单精确指令。"
               "出于安全建议保持关闭"),

    # ---------------- 日志 ----------------
    # 日志级别/目录不属于某个既有配置文件，改它们不该去动 apps.json。
    # 单独存一份运行时覆盖文件 runtime_settings.json（本模块自动创建）。
    _item("log.level", "日志级别", "日志", "enum", "INFO",
          "runtime_settings.json:log_level", options=["DEBUG", "INFO", "WARNING", "ERROR"],
          reload=True,
          help="DEBUG 最啰嗦（排错用），INFO 日常，WARNING 只记问题。改完可热生效"),
    _item("log.dir", "日志目录", "日志", "path", "logs",
          "runtime_settings.json:log_dir", reload=True,
          help="按日期每天一个文件：<目录>/voice_YYYYMMDD.log"),

    # ---------------- 界面 ----------------
    _item("ui.theme", "界面主题", "界面", "enum", "auto",
          "apps.json:_环境:ui_theme",
          options=["auto", "light", "dark"],
          reload=True,
          help="设置界面的配色。auto=跟随系统"),
]


# ================================================================ 分组顺序
#: UI 的展示顺序（写死顺序而不是 sorted，因为分组有逻辑先后）
GROUPS = ["语音", "热键", "启动", "音量", "网络", "日志", "界面"]

_BY_KEY = {item["key"]: item for item in SCHEMA}


def _group_of(key: str) -> Optional[str]:
    it = _BY_KEY.get(key)
    return it["group"] if it else None


# ================================================================ storage 解析

def _split_storage(storage: str):
    """'apps.json:_环境:whisper_size' → ('apps.json', ['_环境','whisper_size'])"""
    parts = storage.split(":")
    return parts[0], parts[1:]


def _storage_get(storage: str, default=None):
    """按 storage 描述取当前值。"""
    file, segs = _split_storage(storage)
    if file == "const":
        # const:<名字> —— 从代码常量里取
        name = segs[0] if segs else ""
        return _const_snapshot().get(name, default)
    if not segs:
        # 整个文件就是一个值（纯文本）
        txt = _read_text(file)
        return txt if txt != "" else default
    try:
        data = _read_json(file)
    except Exception:                                    # noqa: BLE001
        return default
    cur = data
    for s in segs:
        if isinstance(cur, dict) and s in cur:
            cur = cur[s]
        elif isinstance(cur, list) and s.isdigit() and int(s) < len(cur):
            cur = cur[int(s)]
        else:
            return default
    return cur


def _storage_set(storage: str, value) -> None:
    """按 storage 描述写回。只支持 json 与纯文本（const 只读）。"""
    file, segs = _split_storage(storage)
    if file == "const":
        raise PermissionError("代码常量只读，不能写")
    if not segs:
        _write_text_atomic(file, str(value))
        return
    data = _read_json(file)
    cur = data
    for s in segs[:-1]:
        if isinstance(cur, dict):
            if s not in cur or not isinstance(cur[s], (dict, list)):
                cur[s] = {}
            cur = cur[s]
        elif isinstance(cur, list) and s.isdigit():
            i = int(s)
            while len(cur) <= i:
                cur.append({})
            cur = cur[i]
    last = segs[-1]
    if isinstance(cur, dict):
        cur[last] = value
    elif isinstance(cur, list) and last.isdigit():
        i = int(last)
        while len(cur) <= i:
            cur.append(None)
        cur[i] = value
    else:
        raise TypeError(f"storage 路径无法写入：{storage}")
    _write_json_atomic(file, data)


# ================================================================ 类型转换 & 校验

def _coerce(item: dict, value):
    """把外部传来的值转成内部类型。返回 (ok, converted_or_error_msg)。"""
    t = item["type"]
    if t == "int":
        if isinstance(value, bool):
            return False, "需要整数，收到布尔值"
        try:
            return True, int(float(value)) if isinstance(value, float) \
                else int(str(value).strip())
        except (TypeError, ValueError):
            return False, f"需要整数，收到 {value!r}"
    if t == "float":
        try:
            return True, float(value)
        except (TypeError, ValueError):
            return False, f"需要数字，收到 {value!r}"
    if t == "bool":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, (int, float)):
            return True, bool(value)
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "on", "是", "开"):
                return True, True
            if low in ("false", "0", "no", "off", "否", "关"):
                return True, False
        return False, f"需要布尔值，收到 {value!r}"
    if t == "enum":
        return True, str(value).strip()
    if t == "list":
        if isinstance(value, (list, tuple)):
            return True, [str(x).strip() for x in value if str(x).strip()]
        if isinstance(value, str):
            # 逗号（中英文）分隔 ↔ list
            parts = [p.strip() for p in value.replace("，", ",").split(",")]
            return True, [p for p in parts if p]
        return False, f"需要列表或逗号分隔字符串，收到 {value!r}"
    # str / path
    if isinstance(value, (dict, list)):
        return False, f"需要字符串，收到 {type(value).__name__}"
    return True, str(value)


def validate(key: str, value, *, from_default: bool = False) -> Result:
    """校验一个值（不写盘）。返回 (ok, 转换后的值)。

    from_default=True 表示「这是 schema 里的默认值」，用于 reset：
    默认值本身是权威的，不该被「非空」这类校验拒绝
    （例如 whisper.model_path 的默认值就是空串 = 用系统缓存目录）。
    """
    item = _BY_KEY.get(key)
    if item is None:
        return Result.fail(f"没有这个配置项：{key}", SET_UNKNOWN_KEY, key=key)
    if item.get("readonly"):
        return Result.fail(f"「{item['label']}」是只读项，不能修改",
                           SET_READONLY, key=key)

    ok, conv = _coerce(item, value)
    if not ok:
        return Result.fail(conv, SET_BAD_TYPE, key=key, value=value)

    # 范围
    if item["type"] in ("int", "float"):
        if item["min"] is not None and conv < item["min"]:
            return Result.fail(
                f"{item['label']} 不能小于 {item['min']}（收到 {conv}）",
                SET_OUT_OF_RANGE, key=key, min=item["min"], max=item["max"])
        if item["max"] is not None and conv > item["max"]:
            return Result.fail(
                f"{item['label']} 不能大于 {item['max']}（收到 {conv}）",
                SET_OUT_OF_RANGE, key=key, min=item["min"], max=item["max"])

    # 枚举
    if item["type"] == "enum":
        opts = item.get("options") or []
        if conv not in opts:
            return Result.fail(
                f"{item['label']} 只能是 {'/'.join(opts)} 之一（收到 {conv!r}）",
                SET_BAD_ENUM, key=key, options=opts)

    # 字符串非空（默认值豁免：schema 里写空串是「有意为之」）
    if item["type"] == "str" and not conv.strip() and not from_default:
        return Result.fail(f"{item['label']} 不能为空", SET_EMPTY, key=key)

    # 搜索模板必须含 {query}
    if item.get("must_have_query") and "{query}" not in conv:
        return Result.fail(
            f"{item['label']} 必须包含 {{query}} 占位符（当前：{conv!r}）",
            SET_NO_QUERY, key=key)

    # 路径不存在：只警告不拒绝
    warnings = []
    if item["type"] == "path" and conv and not os.path.exists(conv):
        warnings.append(f"路径不存在：{conv}（可以先保存，用时再建）")

    return Result.success(value=conv, warnings=warnings)


# ================================================================ 公共 API

def groups() -> List[str]:
    """分组列表，按 UI 展示顺序。"""
    present = {item["group"] for item in SCHEMA}
    ordered = [g for g in GROUPS if g in present]
    # SCHEMA 里出现但 GROUPS 没登记的组，补在后面（不让它消失）
    ordered += [g for g in sorted(present) if g not in ordered]
    return ordered


def schema(group=None) -> List[dict]:
    """元数据列表；给 group 时只返回该组。返回的都是副本，改它不影响内部。"""
    items = SCHEMA if group is None else [i for i in SCHEMA if i["group"] == group]
    return [dict(i) for i in items]


def _effective_value(item: dict):
    """算一个项「现在实际生效」的值。

    规则：
      · const 存储 → 代码里的真实值（不是 schema 的 default）
      · 其它 → 文件里读到的值；文件里没有则用 default
    """
    file, segs = _split_storage(item["storage"])
    if file == "const":
        got = _storage_get(item["storage"], item["default"])
        return got
    raw = _storage_get(item["storage"], _MISSING)
    if raw is _MISSING:
        return item["default"]
    return raw


_MISSING = object()


def get(key: str, default=None):
    """读一个配置项当前值（已做类型修正）。没有此项返回 default。"""
    item = _BY_KEY.get(key)
    if item is None:
        return default
    try:
        val = _effective_value(item)
    except Exception:                                    # noqa: BLE001
        return default
    if val is _MISSING:
        return item["default"]
    # 做一次类型修正，保证 get 出来的类型和 schema 声明一致
    ok, conv = _coerce(item, val)
    return conv if ok else item["default"]


def load_all() -> Dict[str, Any]:
    """所有配置的扁平 dict：{key: value}。"""
    out = {}
    for item in SCHEMA:
        try:
            out[item["key"]] = get(item["key"], item["default"])
        except Exception:                                # noqa: BLE001
            out[item["key"]] = item["default"]
    return out


def effective(key: str) -> str:
    """这个配置改完之后怎么生效：'now' / 'reload' / 'restart'。

    约定：
      now     立即生效（内存对象直接改）
      reload  需要重载配置/重启服务进程（不用重启整个应用）
      restart 需要重启应用
    未知 key 返回 'now'（无害的默认）。
    """
    item = _BY_KEY.get(key)
    if item is None:
        return "now"
    if item.get("restart"):
        return "restart"
    if item.get("reload"):
        return "reload"
    return "now"


def changed_keys() -> Dict[str, dict]:
    """与默认值不同的项：{key: {"default": d, "current": c}}。"""
    out = {}
    for item in SCHEMA:
        cur = get(item["key"], item["default"])
        dft = item["default"]
        # 标量直接比；list 比内容
        if isinstance(dft, list) or isinstance(cur, list):
            same = list(cur or []) == list(dft or [])
        else:
            same = cur == dft
        if not same:
            out[item["key"]] = {"default": dft, "current": cur}
    return out


def set_value(key: str, value, *, from_default: bool = False) -> Result:
    """校验 + 写入 + 标记生效方式。

    成功：Result.success(value=新值, key=..., effect="restart"/"reload"/"now")
    失败：Result.fail(原因, code)，**不会动文件**。
    只读项（代码常量）：返回 Result.fail(..., SET_READONLY)，并提示怎么改源码。

    from_default=True 仅供 reset() 内部使用（默认值豁免「非空」校验）。
    """
    item = _BY_KEY.get(key)
    if item is None:
        return Result.fail(f"没有这个配置项：{key}", SET_UNKNOWN_KEY, key=key)

    vr = validate(key, value, from_default=from_default)
    if not vr.ok:
        if vr.code == SET_READONLY:
            return Result.fail(
                vr.error + "（代码常量需要改源码里的常量定义）",
                SET_READONLY, key=key, storage=item["storage"])
        return vr                   # 类型/范围/枚举错误

    newval = vr.value
    warns = vr.detail.get("warnings") or []

    try:
        _storage_set(item["storage"], newval)
    except PermissionError as e:
        return Result.fail(str(e), SET_READONLY, key=key)
    except Exception as e:                               # noqa: BLE001
        return Result.fail(f"写入失败：{e}", SET_IO_ERROR, key=key)

    eff = effective(key)
    return Result.success(value=newval, key=key, effect=eff,
                          label=item["label"], warnings=warns)


def reset(key=None) -> Result:
    """恢复默认。key=None 表示全部恢复。返回成功项数。"""
    if key is not None:
        item = _BY_KEY.get(key)
        if item is None:
            return Result.fail(f"没有这个配置项：{key}", SET_UNKNOWN_KEY, key=key)
        if item.get("readonly"):
            return Result.fail("只读项没有默认值可恢复", SET_READONLY, key=key)
        r = set_value(key, item["default"], from_default=True)
        if r.ok:
            return Result.success(value=1, keys=[key], effect=r.detail.get("effect"))
        return r

    done, failed = [], []
    for item in SCHEMA:
        if item.get("readonly"):
            continue
        r = set_value(item["key"], item["default"], from_default=True)
        (done if r.ok else failed).append(item["key"])
    if failed:
        return Result.fail(f"部分恢复失败：{', '.join(failed)}", SET_IO_ERROR,
                           restored=done, failed=failed)
    return Result.success(value=len(done), keys=done)


# ================================================================ 热重载

def apply(key: str) -> Result:
    """把配置真正应用到运行时。

    能热生效的（日志级别、音量上限）直接改内存对象；
    需要重启的返回提示，不做假装成功。
    """
    item = _BY_KEY.get(key)
    if item is None:
        return Result.fail(f"没有这个配置项：{key}", SET_UNKNOWN_KEY, key=key)

    val = get(key, item["default"])
    eff = effective(key)

    if eff == "restart":
        return Result.success(value=val, key=key, effect="restart",
                              applied=False,
                              note=f"「{item['label']}」需要重启应用才生效")

    if key == "log.level":
        try:
            from voicecore import log as vlog
            vlog.setup_logging(level=str(val))
            return Result.success(value=val, key=key, effect=eff,
                                  applied=True, note=f"日志级别已切换到 {val}")
        except Exception as e:                           # noqa: BLE001
            return Result.fail(f"应用日志级别失败：{e}", SET_IO_ERROR, key=key)

    if key == "volume.limit":
        try:
            from voicecore import capabilities
            if len(capabilities.CAPS) == 0:
                capabilities._init_capabilities()
            vol = capabilities.CAPS.get("音量")
            if vol is None or vol.level is None:
                return Result.fail("找不到音量能力", SET_IO_ERROR, key=key)
            vol.level.limit = int(val)
            return Result.success(value=int(val), key=key, effect=eff,
                                  applied=True)
        except Exception as e:                           # noqa: BLE001
            return Result.fail(f"应用音量上限失败：{e}", SET_IO_ERROR, key=key)

    return Result.success(value=val, key=key, effect=eff, applied=False,
                          note="该项需要重载配置后生效")


# ================================================================ 应用 / 剧本

def list_apps() -> List[dict]:
    """25 个应用配置（不是标量，单独列出给 UI 做列表）。

    返回 [{"name", "aliases", "has_search", "search_categories"}]。
    """
    try:
        data = _read_json("apps.json")
    except Exception:                                    # noqa: BLE001
        return []
    out = []
    for name, cfg in data.items():
        if name.startswith("_") or not isinstance(cfg, dict):
            continue
        search = cfg.get("search") if isinstance(cfg.get("search"), dict) else None
        out.append({
            "name": name,
            "aliases": list(cfg.get("aliases") or []),
            "launch_type": (cfg.get("launch") or {}).get("type", "")
            if isinstance(cfg.get("launch"), dict) else "",
            "has_search": bool(search),
            "search_categories": [k for k in ((search or {}).get("types") or {})
                                  if k],
        })
    return out


def list_playbooks() -> List[dict]:
    """剧本列表：[{"name", "triggers", "steps"}]。"""
    try:
        data = _read_json("playbooks.json")
    except Exception:                                    # noqa: BLE001
        return []
    out = []
    for name, cfg in data.items():
        if name.startswith("_") or not isinstance(cfg, dict):
            continue
        out.append({
            "name": name,
            "triggers": list(cfg.get("triggers") or []),
            "steps": len(cfg.get("steps") or []),
        })
    return out
