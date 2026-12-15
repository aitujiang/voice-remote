# -*- coding: utf-8 -*-
"""voicecore.rules —— 用户自定义规则（多动作）

===============================================================================
这是什么
===============================================================================

用户在设置页里自己写「说什么 → 做什么」，比剧本更轻、比内置路由更灵活：

    「晚安」 → 弹通知「晚安」 + 运行剧本「截图」
    「打开(.+?)文件夹」 → 打开那个文件夹            （正则捕获组给参数）

一条规则 = 一次匹配（say）+ 一串动作（actions，**按数组顺序执行**）。

===============================================================================
和剧本（playbooks）的区别
===============================================================================

  剧本          写死在 playbooks.json，一种说法对应一串固定动作
  规则          用户在网页上增删改，支持正则/占位符/条件，一条规则多动作

两者最终都落到同一批 act_* 函数上，所以行为一致；规则只是多了「谁、什么时候、
拿什么参数」这一层。规则命中时走 Tier 0.9 / 1.9，优先级高于/低于内置六层。

===============================================================================
数据结构
===============================================================================

    {
      "version": 1,
      "rules": [
        {
          "id": "r001",
          "name": "晚安",
          "enabled": true,
          "priority": "first",          # first=Tier 0.9 / last=Tier 1.9
          "say": {"any": ["晚安", "睡觉了"]},
          "actions": [
            {"type": "notify", "text": "晚安"},
            {"type": "playbook", "name": "截图"}
          ],
          "on_error": "continue",       # continue / stop
          "when": {"weekday": [1,2,3], "hour": [22,23]}   # 可选
        }
      ]
    }

===============================================================================
「说什么」的四种写法（say）
===============================================================================

    ["晚安", "睡觉了"]              数组 = 任意一个被包含即命中（any）
    {"any": [...]}                  显式 any
    {"all": ["B站", "视频"]}        全部都要包含
    {"regex": "^打开(.+?)文件夹$"}  正则；捕获组给占位符 {1} {2}…
    {"prefix": ["打开"]}            以其中之一开头

===============================================================================
占位符（动作参数里可用）
===============================================================================

    {1} {2} …    正则捕获组
    {rest}       去掉触发词后剩下的文字（any/all/prefix 命中时也有）
    {text}       整句原话

===============================================================================
安全约定（重要）
===============================================================================

· 只注册 10 种动作 type，**不提供任意函数调用**（白名单 dict，不是 getattr）
· dry=True 时**一个真实动作都不执行**，只返回「本来会做什么」。
  ⚠ 特别注意 _open_folder：它本身没有 dry 参数，会真的拉起 explorer，
    所以必须由本模块在 dry 分支里提前拦掉。
"""

import os
import re
import json
import time
import random
import string
import tempfile
import datetime as _dt

from voicecore.result import Result, E

__all__ = [
    "load_rules", "save_rules", "match_rules", "execute_rule",
    "validate_rule", "normalize_rule", "new_rule_id",
    "ACTION_TYPES", "ACTION_PARAMS", "GROUP_OF", "GROUP_ORDER", "group_of_rule",
    "describe_action", "describe_say", "RULES_PATH",
]

RULES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "routes.json")

# 规则文件版本。以后结构变了靠它做迁移，别默默读错。
RULES_VERSION = 1

# ---------------------------------------------------------------- 动作类型

# 10 种动作，**全部**在这里登记。新增动作必须同时加进 _RUNNERS，
# 否则 validate_rule 会报未知类型 —— 这是白名单，不是反射。
ACTION_TYPES = (
    "open_url", "open_app", "open_folder", "open_file",
    "search",
    "capability", "key", "input",
    "playbook", "notify",
)

# 每种动作「给人看的一行说明」里用到的字段（也给前端画摘要用）
ACTION_FIELDS = {
    "open_url": ("url",),
    "open_app": ("app",),
    "open_folder": ("path",),
    "open_file": ("path",),
    "search": ("site", "query", "category"),
    "capability": ("capability", "op", "amount"),
    "key": ("keys", "window"),
    "input": ("text", "window"),
    "playbook": ("name", "params"),
    "notify": ("text",),
}

# 哪些字段是必填的（校验用）
ACTION_REQUIRED = {
    "open_url": ("url",),
    "open_app": ("app",),
    "open_folder": ("path",),
    "open_file": ("path",),
    "search": ("site", "query"),
    "capability": ("capability", "op"),
    "key": ("keys",),
    "input": ("text",),
    "playbook": ("name",),
    "notify": ("text",),
}

# 动作参数表（对外的一致视图；ACTION_FIELDS / ACTION_REQUIRED 与它同源）
# 注意：本轮**只加 open_file**，故意不加 run_script ——
# 「打开一个文件」和「执行一个脚本」是两类风险，后者需要单独设计确认流程。
ACTION_PARAMS = {
    "open_url": ("url",),
    "open_app": ("app",),
    "open_folder": ("path",),
    "open_file": ("path",),
    "search": ("site", "query", "category"),
    "capability": ("capability", "op", "amount"),
    "key": ("keys", "window"),
    "input": ("text", "window"),
    "playbook": ("name", "params"),
    "notify": ("text",),
}

# 控制台/设置页的分组：一条规则归到它**第一个动作**的组
GROUP_OF = {
    "open_url": "打开", "open_app": "打开", "open_folder": "打开",
    "open_file": "打开",
    "search": "搜索",
    "capability": "控制", "key": "控制", "input": "控制",
    "playbook": "剧本",
    "notify": "提醒",
}

# 界面上的分组顺序（固定的五组，不按字典序乱跳）
GROUP_ORDER = ("打开", "搜索", "控制", "剧本", "提醒")

VALID_PRIORITY = ("first", "last")
VALID_ON_ERROR = ("continue", "stop")


# ================================================================ 工具

def new_rule_id(existing=None):
    """生成一个没被占用的规则 id（r001 这种）。"""
    used = set()
    for r in (existing or []):
        rid = r.get("id") if isinstance(r, dict) else None
        if rid:
            used.add(str(rid))
    n = 1
    while True:
        rid = "r%03d" % n
        if rid not in used:
            return rid
        n += 1


def group_of_rule(rule):
    """规则归到哪一组 = 第一个动作的组。没有动作时归「提醒」当兜底。"""
    actions = rule.get("actions") or []
    if isinstance(actions, dict):
        actions = [actions]
    for act in actions:
        if isinstance(act, dict):
            g = GROUP_OF.get(act.get("type"))
            if g:
                return g
    return GROUP_ORDER[-1]


def _norm_key(s):
    """去掉标点空格并转小写，用于「包含」判断。

    复用 config.normalize 的规则，避免两处归一化不一致导致「明明说了却不命中」。
    """
    try:
        from voicecore.config import normalize
        return normalize(str(s or ""))
    except Exception:
        drop = " \t\r\n，。！？、.!?~·-—「」【】()（）\"'“”‘’"
        return "".join(ch for ch in str(s or "") if ch not in drop).lower()


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [x for x in v if x is not None]
    return [v]


# ================================================================ 校验 / 规范化

def normalize_rule(raw):
    """补默认值，返回一个结构完整的规则 dict（不改原对象）。

    只补缺省，**不吞掉错误**：类型不对的字段留给 validate_rule 去报。
    """
    if not isinstance(raw, dict):
        return {}
    out = dict(raw)

    out.setdefault("name", "")
    out.setdefault("enabled", True)
    out.setdefault("priority", "first")
    out.setdefault("on_error", "continue")
    out.setdefault("actions", [])
    if "say" not in out:
        out["say"] = []

    # actions 允许写成单个对象（图省事），统一成数组
    if isinstance(out["actions"], dict):
        out["actions"] = [out["actions"]]
    if not isinstance(out["actions"], list):
        out["actions"] = []

    # 每条动作也补一下默认空参数，前端画表单时不用每处判空
    acts = []
    for a in out["actions"]:
        if not isinstance(a, dict):
            acts.append(a)
            continue
        b = dict(a)
        for f in ACTION_FIELDS.get(b.get("type"), ()):
            b.setdefault(f, "" if f not in ("amount", "params") else None)
        acts.append(b)
    out["actions"] = acts

    # when 允许直接给 dict；其它类型留给校验
    return out


def validate_say(say):
    """校验 say 的四种写法。返回 (ok, 错误说明, 归一化后的 say)。"""
    if isinstance(say, str):
        if not say.strip():
            return False, "say 不能为空字符串", None
        return True, "", {"any": [say]}
    if isinstance(say, (list, tuple)):
        items = [str(x) for x in say if str(x or "").strip()]
        if not items:
            return False, "say 数组里至少要有一个非空说法", None
        return True, "", {"any": items}
    if not isinstance(say, dict):
        return False, "say 必须是数组或对象", None

    keys = [k for k in ("any", "all", "regex", "prefix") if k in say]
    if not keys:
        return False, "say 对象里要有 any / all / regex / prefix 之一", None
    if len(keys) > 1:
        return False, "say 对象里只能有一种写法，实际有多种：%s" % "/".join(keys), None

    kind = keys[0]
    val = say[kind]
    if kind == "regex":
        if not isinstance(val, str) or not val.strip():
            return False, "regex 必须是非空字符串", None
        try:
            re.compile(val)
        except re.error as e:
            return False, "正则写错了：%s" % e, None
        return True, "", {"regex": val}

    items = [str(x) for x in _as_list(val) if str(x or "").strip()]
    if not items:
        return False, "%s 里至少要有一个非空说法" % kind, None
    return True, "", {kind: items}


def validate_rule(rule):
    """校验一条规则。返回 Result；成功时 detail 里带归一化后的规则。"""
    if not isinstance(rule, dict):
        return Result.fail("规则必须是一个对象", E.INTERNAL)

    norm = normalize_rule(rule)

    # ---- 名称 ----
    name = norm.get("name")
    if not isinstance(name, str) or not name.strip():
        return Result.fail("规则名不能为空", E.INTERNAL)

    # ---- 枚举字段 ----
    if norm.get("priority") not in VALID_PRIORITY:
        return Result.fail(
            "priority 只能是 first 或 last，实际 %r" % (norm.get("priority"),),
            E.INTERNAL)
    if norm.get("on_error") not in VALID_ON_ERROR:
        return Result.fail(
            "on_error 只能是 continue 或 stop，实际 %r" % (norm.get("on_error"),),
            E.INTERNAL)
    if not isinstance(norm.get("enabled"), bool):
        return Result.fail("enabled 必须是 true/false", E.INTERNAL)

    # ---- say ----
    ok, why, say = validate_say(norm.get("say"))
    if not ok:
        return Result.fail(why, E.INTERNAL)
    norm["say"] = say

    # ---- actions ----
    acts = norm.get("actions")
    if not isinstance(acts, list) or not acts:
        return Result.fail("至少要有一个动作", E.INTERNAL)
    cleaned = []
    for i, a in enumerate(acts, 1):
        if not isinstance(a, dict):
            return Result.fail("第 %d 个动作不是对象" % i, E.INTERNAL)
        t = a.get("type")
        if t not in ACTION_TYPES:
            return Result.fail(
                "第 %d 个动作的类型 %r 不认识（可用：%s）"
                % (i, t, "/".join(ACTION_TYPES)), E.INTERNAL)
        for f in ACTION_REQUIRED[t]:
            v = a.get(f)
            if v is None or (isinstance(v, str) and not v.strip()):
                return Result.fail(
                    "第 %d 个动作（%s）缺少必填参数 %s" % (i, t, f), E.INTERNAL)
        # capability 的 op 必须是三选一
        if t == "capability":
            op = str(a.get("op") or "").strip().lower()
            if op not in ("increase", "decrease", "set"):
                return Result.fail(
                    "第 %d 个动作（capability）的 op 只能是 "
                    "increase/decrease/set，实际 %r" % (i, a.get("op")), E.INTERNAL)
            a = dict(a, op=op)
            amt = a.get("amount")
            if amt not in (None, "") and not isinstance(amt, (int, float)):
                try:
                    a = dict(a, amount=int(str(amt).strip()))
                except (TypeError, ValueError):
                    return Result.fail(
                        "第 %d 个动作（capability）的 amount 必须是数字" % i,
                        E.INTERNAL)
        # playbook 的 params 必须是对象
        if t == "playbook":
            p = a.get("params")
            if p is not None and not isinstance(p, dict):
                return Result.fail(
                    "第 %d 个动作（playbook）的 params 必须是对象" % i, E.INTERNAL)
        cleaned.append(a)
    norm["actions"] = cleaned

    # ---- when ----
    when = norm.get("when")
    if when is not None:
        if not isinstance(when, dict):
            return Result.fail("when 必须是对象", E.INTERNAL)
        for k in ("weekday", "hour"):
            if k in when:
                vals = _as_list(when[k])
                try:
                    [{1, 2}.union()]  # noqa
                    nums = [int(x) for x in vals]
                except (TypeError, ValueError):
                    return Result.fail("when.%s 里只能是数字" % k, E.INTERNAL)
                lo, hi = (1, 7) if k == "weekday" else (0, 23)
                for n in nums:
                    if not (lo <= n <= hi):
                        return Result.fail(
                            "when.%s 的取值 %d 超出范围 %d~%d" % (k, n, lo, hi),
                            E.INTERNAL)
                when = dict(when, **{k: nums})
        norm["when"] = when

    return Result.success(value=norm, rule=norm)


# ================================================================ 读写

def _rules_path(path=None):
    return path or RULES_PATH


def _atomic_write(path, text):
    """先写同目录临时文件再 os.replace，避免读到写了一半的规则文件。

    编码固定 utf-8（**不加 BOM**，AGENTS.md 的坑：PowerShell 写文件会带 BOM，
    带 BOM 的 json 用 utf-8 读会在开头多一个 \\ufeff 直接解析失败）。
    """
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".rules_", suffix=".json", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_rules(path=None):
    """读规则文件，返回规则列表。

    文件不存在 / 内容坏了 → 返回 []（不让设置页因为一个坏文件整页白掉）。
    读的时候用 utf-8-sig：用户可能用记事本改过，带 BOM 也要能读。
    """
    p = _rules_path(path)
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []

    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = raw.get("rules") or []
    else:
        return []

    out = []
    for r in items:
        if not isinstance(r, dict):
            continue
        n = normalize_rule(r)
        if not n.get("id"):
            n["id"] = new_rule_id(out)
        out.append(n)
    return out


def save_rules(rules, path=None):
    """原子写规则文件。返回 Result。"""
    if isinstance(rules, dict):
        rules = rules.get("rules", [])
    if not isinstance(rules, list):
        return Result.fail("rules 必须是数组", E.INTERNAL)

    cleaned = []
    seen = set()
    for i, r in enumerate(rules, 1):
        vr = validate_rule(r)
        if not vr.ok:
            return Result.fail("第 %d 条规则不合法：%s" % (i, vr.error), E.INTERNAL,
                               index=i)
        n = vr.value
        n = dict(n)
        if not n.get("id"):
            n["id"] = new_rule_id(cleaned)
        if n["id"] in seen:
            return Result.fail("规则 id 重复：%s" % n["id"], E.INTERNAL)
        seen.add(n["id"])
        cleaned.append(n)

    payload = {"version": RULES_VERSION, "rules": cleaned}
    try:
        _atomic_write(_rules_path(path),
                      json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except Exception as e:            # noqa: BLE001
        return Result.fail("写入规则文件失败：%s" % e, E.INTERNAL)

    return Result.success(value=cleaned, count=len(cleaned),
                          path=_rules_path(path))


# ================================================================ 匹配

def _when_ok(when, now=None):
    """条件是否满足。没写 when = 永远满足。"""
    if not when:
        return True
    now = now or _dt.datetime.now()
    try:
        wd = when.get("weekday")
        if wd:
            # datetime.weekday(): 周一=0 … 周日=6；配置里用 1~7（周一=1）
            if (now.weekday() + 1) not in [int(x) for x in _as_list(wd)]:
                return False
        hr = when.get("hour")
        if hr:
            if now.hour not in [int(x) for x in _as_list(hr)]:
                return False
    except (TypeError, ValueError):
        return False
    return True


def _match_say(say, text):
    """按 say 的写法匹配。

    返回 (命中?, captures(list), rest(str))。captures 是正则捕获组。
    rest = 原句里去掉命中的触发词之后剩下的文字。
    """
    raw = str(text or "")
    norm = _norm_key(raw)

    # 显式正则：捕获组原样返回（保留原始大小写/标点，因为要拿去当参数）
    if isinstance(say, dict) and say.get("regex"):
        try:
            m = re.search(say["regex"], raw)
        except re.error:
            return False, [], ""
        if not m:
            return False, [], ""
        caps = [g if g is not None else "" for g in m.groups()]
        rest = (raw[:m.start()] + raw[m.end():]).strip()
        return True, caps, rest

    # any / all / prefix（都基于归一化后的文本）
    if isinstance(say, str):
        say = {"any": [say]}
    if isinstance(say, (list, tuple)):
        say = {"any": list(say)}
    if not isinstance(say, dict):
        return False, [], ""

    if "any" in say:
        for w in _as_list(say["any"]):
            nw = _norm_key(w)
            if nw and nw in norm:
                return True, [], _strip_word(raw, str(w))
        return False, [], ""

    if "all" in say:
        words = [str(w) for w in _as_list(say["all"])]
        if not words:
            return False, [], ""
        for w in words:
            nw = _norm_key(w)
            if not nw or nw not in norm:
                return False, [], ""
        rest = raw
        for w in words:
            rest = _strip_word(rest, w)
        return True, [], rest.strip()

    if "prefix" in say:
        for w in _as_list(say["prefix"]):
            nw = _norm_key(w)
            if nw and norm.startswith(nw):
                return True, [], _strip_word(raw, str(w))
        return False, [], ""

    return False, [], ""


def _strip_word(raw, word):
    """从原句里去掉 word（尽量按原文出现的位置删，保持剩下的文字自然）。"""
    idx = raw.find(word)
    if idx >= 0:
        return (raw[:idx] + raw[idx + len(word):]).strip()
    # 原文找不到（可能是归一化后才匹配上的），退一步：把每个归一化字符删掉
    out = []
    i = 0
    target = list(word)
    for ch in raw:
        if i < len(target) and ch == target[i]:
            i += 1
            continue
        out.append(ch)
    return "".join(out).strip()


def fill_action(value, captures, rest, text):
    """把动作参数里的 {1} {2} {rest} {text} 替换掉。

    与剧本的 fill() 不冲突：这里多了 {rest} 和 {N} 捕获组。
    """
    if not isinstance(value, str):
        return value

    def repl(m):
        key = m.group(1).strip()
        if key.isdigit():
            n = int(key)
            if 1 <= n <= len(captures):
                return captures[n - 1]
            return ""
        if key == "rest":
            return rest
        if key == "text":
            return text
        return m.group(0)       # 不认识的占位符原样留着，便于排查

    return re.sub(r"\{([^{}]+)\}", repl, value)


def match_rules(text, priority="first", rules=None, now=None):
    """在规则里找一条命中的。

    返回 (rule, captures, rest) 或 None。
    · 只看 enabled 且 priority 匹配的规则
    · 按**文件里的顺序**取第一条命中的（用户排在前面的优先）
    · when 条件不满足的直接跳过
    """
    if rules is None:
        rules = load_rules()
    if not isinstance(rules, list):
        return None

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if not rule.get("enabled", True):
            continue
        if (rule.get("priority") or "first") != priority:
            continue
        if not _when_ok(rule.get("when"), now=now):
            continue
        hit, caps, rest = _match_say(rule.get("say"), text)
        if hit:
            return rule, caps, rest
    return None


# ================================================================ 执行

# 这些动作在 dry 模式下只返回预告字符串，绝不碰系统
_DRY_TEXT = {
    "open_url": "打开网页 {url}",
    "open_app": "启动程序 {app}",
    "open_folder": "打开文件夹 {path}",
    "open_file": "打开文件 {path}",
    "search": "在 {site} 搜索 {query}",
    "capability": "把 {capability} {op} {amount}",
    "key": "按键 {keys}",
    "input": "输入「{text}」",
    "playbook": "运行剧本 {name}",
    "notify": "弹通知「{text}」",
}


def _dry_msg(act):
    tpl = _DRY_TEXT.get(act.get("type"), "执行 {type}")
    out = tpl
    for k, v in act.items():
        out = out.replace("{%s}" % k, "" if v is None else str(v))
    return "[dry] " + out


def _dry_precheck(act, apps, books):
    """dry 模式下的可行性检查：只读配置，不碰系统。返回错误说明或 None。

    这些检查花不了多少时间（读的是已经加载好的 apps/books dict），
    换来的是「预览时就能发现参数写错」。
    """
    t = act.get("type")
    try:
        if t == "playbook":
            name = act.get("name") or ""
            if not isinstance((books or {}).get(name), dict):
                avail = [k for k in (books or {}) if not k.startswith("_")]
                return "没有这个剧本：%s（可用：%s）" % (
                    name, "/".join(avail) if avail else "无")

        elif t == "capability":
            from voicecore import capabilities as C
            name = act.get("capability") or ""
            if C.CAPS.find_by_name(name) is None:
                have = [c.name for c in C.CAPS.all()]
                return "没有这个能力：%s（可用：%s）" % (
                    name, "/".join(have) if have else "无")

        elif t == "search":
            url, who, _cat = _build_search_url(act.get("site"),
                                               act.get("query"),
                                               act.get("category") or "")
            if not url:
                return str(who)

        elif t == "open_folder":
            p = os.path.expandvars(str(act.get("path") or "").strip().strip('"'))
            if p and not os.path.isdir(p):
                return "文件夹不存在：%s" % p

        elif t == "open_file":
            # dry 下只做「文件在不在」的检查，绝不真打开
            p = os.path.expandvars(str(act.get("path") or "").strip().strip('"'))
            if p and not os.path.exists(p):
                return "文件不存在：%s" % p

        elif t == "open_app":
            app = act.get("app") or ""
            hit = None
            try:
                from voicecore.matching import match_app
                hit, _how = match_app(app, apps or {})
            except Exception:         # noqa: BLE001
                hit = None
            if not hit:
                return "没有这个应用：%s" % app
    except Exception:                 # noqa: BLE001
        return None                   # 预检自己出错就不要误报失败
    return None


def _run_action(act, apps, books, dry, emit):
    """执行单个动作。返回 (ok, msg)。

    ⚠ 所有真正的系统调用都集中在这里，是唯一需要审的地方。
    """
    t = act.get("type")
    params = {}

    # ---- dry：一个真实调用都不做 ----
    # 注意 _open_folder 本身没有 dry 参数，会真的拉起 explorer，
    # 所以必须在到达它之前就拦住。
    #
    # 但 dry 也不能「一律成功」：那样 on_error 的 continue/stop 就测不出来，
    # 用户预览时也看不出「这个剧本名写错了」。所以 dry 里仍做**无副作用的
    # 可行性检查**（剧本是否存在、能力是否存在、文件夹是否存在）。
    if dry:
        bad = _dry_precheck(act, apps, books)
        if bad:
            return False, "[dry] " + bad
        return True, _dry_msg(act)

    try:
        if t == "open_url":
            from voicecore.actions import act_open_url
            return act_open_url(act.get("url", ""), params, dry)

        if t == "open_app":
            from voicecore.actions import act_open_app
            return act_open_app(act.get("app", ""), apps, params, dry)

        if t == "open_folder":
            from voicecore.actions import _open_folder
            return _open_folder(act.get("path", ""))

        if t == "open_file":
            # 文件打开走 os.startfile（Windows）：它用系统默认程序打开，
            # 等同双击。和 open_folder 不同，_run_action 到达这里时
            # dry 已经在最上面拦掉了，所以这里一定是真执行。
            path = os.path.expandvars(str(act.get("path") or "").strip().strip('"'))
            if not path:
                return False, "文件路径为空"
            if not os.path.exists(path):
                return False, "文件不在了：%s" % path
            try:
                os.startfile(path)                      # Windows 专用
            except Exception as e:          # noqa: BLE001
                return False, "打开文件失败：%s" % e
            return True, "已打开文件「%s」" % os.path.basename(path)

        if t == "search":
            url, site, cat = _build_search_url(act.get("site"),
                                               act.get("query"),
                                               act.get("category") or "")
            if not url:
                return False, site        # site 位置放的是错误说明
            from voicecore.actions import act_open_url
            return act_open_url(url, params, dry)

        if t == "capability":
            from voicecore import capabilities as C
            cap = C.CAPS.find_by_name(act.get("capability"))
            if cap is None:
                return False, "没有这个能力：%s" % act.get("capability")
            return C.apply_capability(cap, act.get("op") or "set",
                                      act.get("amount"), dry=False, emit=emit)

        if t == "key":
            from voicecore.actions import act_key
            step = {"keys": act.get("keys", ""), "window": act.get("window") or ""}
            return act_key(step, params, dry)

        if t == "input":
            from voicecore.actions import act_input
            step = {"text": act.get("text", ""), "window": act.get("window") or ""}
            return act_input(step, params, dry)

        if t == "playbook":
            from voicecore.router import run_playbook
            name = act.get("name", "")
            book = (books or {}).get(name)
            if not isinstance(book, dict):
                avail = [k for k in (books or {}) if not k.startswith("_")]
                return False, "没有这个剧本：%s（可用：%s）" % (
                    name, "/".join(avail) if avail else "无")
            pb = act.get("params") or {}
            return run_playbook(name, book, pb, apps, dry, emit=emit)

        if t == "notify":
            from voicecore.actions import act_notify
            return act_notify(act.get("text", ""), dry)
    except Exception as e:            # noqa: BLE001
        return False, "执行异常：%s" % e

    return False, "未知动作类型：%s" % t


def _build_search_url(site, query, category=""):
    """复用 VoiceAPI 的搜索 URL 构造逻辑（同一个准 API 配置）。

    返回 (url, 站点名, 分类) 或 (None, 错误说明, "")。
    """
    try:
        from voicecore.api import VoiceAPI
        api = VoiceAPI()
        url, a, b = api._build_search_url(site, query, category)
        if url is None:
            return None, str(a), ""
        return url, a, b
    except Exception as e:            # noqa: BLE001
        return None, "构造搜索地址失败：%s" % e, ""


def execute_rule(rule, captures, rest, text, apps, books,
                 dry=False, emit=None):
    """执行一条规则的全部动作（按数组顺序）。

    返回 Result：
      ok      全部成功才为 True（on_error=continue 时，部分失败仍算失败）
      value   规则名
      detail.action_results 里是每个动作的 (type, ok, message)
    """
    if emit is None:
        emit = lambda *a, **k: None   # noqa: E731  静默

    if not isinstance(rule, dict):
        return Result.fail("规则不是对象", E.INTERNAL)

    actions = rule.get("actions") or []
    if isinstance(actions, dict):
        actions = [actions]
    if not actions:
        return Result.fail("规则里没有动作", E.INTERNAL)

    on_error = rule.get("on_error") or "continue"
    results = []
    failed = 0

    for i, act in enumerate(actions, 1):
        if not isinstance(act, dict):
            results.append({"index": i, "type": "?", "ok": False,
                            "message": "动作不是对象"})
            failed += 1
            continue

        # 占位符替换：复制一份再替换，不改原始规则对象
        # （原始对象在内存里还要用来保存/展示，被替换过就毁了）
        filled = {}
        for k, v in act.items():
            if isinstance(v, str):
                filled[k] = fill_action(v, captures, rest, text)
            elif isinstance(v, dict):
                filled[k] = {kk: (fill_action(vv, captures, rest, text)
                                  if isinstance(vv, str) else vv)
                             for kk, vv in v.items()}
            else:
                filled[k] = v
        filled["type"] = act.get("type")

        label = _action_label(filled)
        emit("  [%d/%d] %s" % (i, len(actions), label))

        ok, msg = _run_action(filled, apps, books, dry, emit)
        emit("       %s %s" % ("OK" if ok else "XX", msg))

        results.append({"index": i, "type": filled.get("type"),
                        "ok": bool(ok), "message": str(msg),
                        "label": label})
        if not ok:
            failed += 1
            if on_error == "stop":
                emit("  !! 第 %d 步失败，按规则设置中止后续动作" % i)
                break

    ok_all = (failed == 0)
    if ok_all:
        msg = "全部完成（%d 个动作）" % len(results)
    else:
        msg = "%d 个动作里有 %d 个失败" % (len(results), failed)

    return Result(ok=ok_all, value=rule.get("name", ""),
                  error="" if ok_all else msg,
                  code="" if ok_all else E.INTERNAL,
                  detail={"rule": rule.get("id"),
                          "rule_name": rule.get("name", ""),
                          "actions": results,
                          "failed": failed,
                          "captures": list(captures or []),
                          "rest": rest or "",
                          "dry": bool(dry)})


# ================================================================ 展示

def _action_label(act):
    """动作的一句话摘要（给日志与界面用）。"""
    t = act.get("type")
    if t == "open_url":
        return "打开网页 %s" % act.get("url", "")
    if t == "open_app":
        return "启动程序 %s" % act.get("app", "")
    if t == "open_folder":
        return "打开文件夹 %s" % act.get("path", "")
    if t == "open_file":
        return "打开文件 %s" % act.get("path", "")
    if t == "search":
        cat = act.get("category")
        return "在 %s 搜索 %s%s" % (act.get("site", ""), act.get("query", ""),
                                   ("（%s）" % cat) if cat else "")
    if t == "capability":
        op = {"increase": "调大", "decrease": "调小", "set": "设为"}.get(
            act.get("op"), act.get("op"))
        amt = act.get("amount")
        return "把 %s %s%s" % (act.get("capability", ""), op,
                              ("" if amt in (None, "") else " %s" % amt))
    if t == "key":
        return "按键 %s" % act.get("keys", "")
    if t == "input":
        return "输入「%s」" % act.get("text", "")
    if t == "playbook":
        return "运行剧本 %s" % act.get("name", "")
    if t == "notify":
        return "弹通知「%s」" % act.get("text", "")
    return str(t)


def describe_action(act):
    """给前端画摘要用：{type, group, label}。"""
    a = act if isinstance(act, dict) else {}
    t = a.get("type")
    filled = dict(a)
    for k in ACTION_FIELDS.get(t, ()):
        filled.setdefault(k, "")
    return {"type": t, "group": GROUP_OF.get(t, ""), "label": _action_label(filled)}


def describe_say(say):
    """给前端画「说：…」那一行用。"""
    if isinstance(say, str):
        return {"kind": "any", "items": [say], "text": say}
    if isinstance(say, (list, tuple)):
        items = [str(x) for x in say]
        return {"kind": "any", "items": items, "text": " / ".join(items)}
    if not isinstance(say, dict):
        return {"kind": "any", "items": [], "text": ""}
    if say.get("regex"):
        return {"kind": "regex", "items": [say["regex"]], "text": say["regex"]}
    for k in ("any", "all", "prefix"):
        if k in say:
            items = [str(x) for x in _as_list(say[k])]
            return {"kind": k, "items": items, "text": " / ".join(items)}
    return {"kind": "any", "items": [], "text": ""}
