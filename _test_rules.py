# -*- coding: utf-8 -*-
"""voicecore.rules 单元测试。

除 open_file 的非 dry 分支把 os.startfile 打桩外，全部用 dry=True 或纯内存，
不会真的打开任何东西、按任何键。
涉及文件读写的用例一律写临时文件，不碰工作区的 routes.json。

覆盖：
  · normalize_rule 补默认值
  · validate_rule 的 10 种动作校验 + 各种非法输入
  · say 的四种写法（any / all / regex / prefix）
  · 占位符 {1} {2} {rest} {text}
  · when 条件（weekday / hour）
  · 多动作按序执行、编号
  · on_error 的 continue / stop
  · 优先级 first / last
  · load_rules / save_rules 的原子写、BOM 兼容、坏文件降级
  · 分组归属（GROUP_OF / group_of_rule）
  · open_file：白名单、参数校验、dry 不真打开、文件不存在返回 False
"""
import io
import os
import sys
import json
import tempfile

if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from voicecore import rules as R  # noqa: E402

PASSED, FAILED = [], []
BAR = "=" * 72


def check(label, cond, detail=""):
    if cond:
        PASSED.append(label)
    else:
        FAILED.append(f"{label}  {detail}")


def section(t):
    print()
    print(BAR)
    print(t)
    print(BAR)


# 复用的真实配置（不打桩，和路由看到的是同一份）
import launcher as L  # noqa: E402

APPS = L.load_apps()
BOOKS = L.load_playbooks()


# ======================================================================
section("[1] normalize_rule 补默认值")

raw = {"name": "测试", "say": ["a"], "actions": [{"type": "notify", "text": "x"}]}
n = R.normalize_rule(raw)
print(f"    {json.dumps(n, ensure_ascii=False)}")
check("[1] 补 enabled=True", n.get("enabled") is True)
check("[1] 补 priority=first", n.get("priority") == "first")
check("[1] 补 on_error=continue", n.get("on_error") == "continue")
check("[1] actions 保持数组", isinstance(n.get("actions"), list))
check("[1] 不改原对象", "enabled" not in raw)

# 单个对象形式的 actions 要归一成数组
n2 = R.normalize_rule({"name": "x", "say": ["a"],
                       "actions": {"type": "notify", "text": "y"}})
check("[1] 单个 action 对象归一成数组",
      isinstance(n2["actions"], list) and len(n2["actions"]) == 1, n2["actions"])

# 空对象不炸
check("[1] normalize_rule({}) 不抛异常", isinstance(R.normalize_rule({}), dict))
check("[1] normalize_rule(None) 返回空 dict", R.normalize_rule(None) == {})


# ======================================================================
section("[2] validate_rule：合法规则")

good = {
    "id": "r001", "name": "晚安", "enabled": True, "priority": "first",
    "say": {"any": ["晚安", "睡觉了"]},
    "actions": [{"type": "notify", "text": "晚安"},
                {"type": "playbook", "name": "截图"}],
    "on_error": "continue",
}
vr = R.validate_rule(good)
print(f"    ok={vr.ok} error={vr.error!r}")
check("[2] 合法规则通过", vr.ok is True, vr.error)
check("[2] 返回归一化规则", isinstance(vr.value, dict) and vr.value.get("name") == "晚安")
check("[2] 保留两个动作", len(vr.value["actions"]) == 2)

# 10 种动作各来一条，都要能过
ALL_ACTIONS = [
    {"type": "open_url", "url": "https://example.com"},
    {"type": "open_app", "app": "记事本"},
    {"type": "open_folder", "path": "C:\\Windows"},
    {"type": "open_file", "path": "D:\\文档\\周报.pdf"},
    {"type": "search", "site": "看B站", "query": "周杰伦"},
    {"type": "capability", "capability": "音量", "op": "increase", "amount": 10},
    {"type": "key", "keys": "^s"},
    {"type": "input", "text": "你好"},
    {"type": "playbook", "name": "截图"},
    {"type": "notify", "text": "完成"},
]
for act in ALL_ACTIONS:
    r = R.validate_rule({"name": "t", "say": ["a"], "actions": [act]})
    check(f"[2] 动作 {act['type']} 能通过校验", r.ok is True, r.error)

check("[2] ACTION_TYPES 正好 10 种", len(R.ACTION_TYPES) == 10, len(R.ACTION_TYPES))


# ======================================================================
section("[3] validate_rule：非法规则全部被拒")


def refused(rule, why):
    r = R.validate_rule(rule)
    print(f"    {why:26} ok={r.ok} err={r.error[:46]!r}")
    return r.ok is False


BASE = {"name": "x", "say": ["a"], "actions": [{"type": "notify", "text": "a"}]}


def with_(**kw):
    d = dict(BASE)
    d.update(kw)
    return d


check("[3] 拒绝空名字", refused(with_(name=""), "空名字"))
check("[3] 拒绝非对象", R.validate_rule("不是对象").ok is False)
check("[3] 拒绝空 say", refused(with_(say=[]), "空 say"))
check("[3] 拒绝空 actions", refused(with_(actions=[]), "空 actions"))
check("[3] 拒绝未知动作类型",
      refused(with_(actions=[{"type": "kill", "process": "x"}]), "kill 不在白名单"))
check("[3] 拒绝任意函数名动作",
      refused(with_(actions=[{"type": "os.system", "cmd": "x"}]), "os.system"))
check("[3] 拒绝缺必填参数",
      refused(with_(actions=[{"type": "open_url"}]), "open_url 缺 url"))
check("[3] 拒绝坏正则",
      refused(with_(say={"regex": "("}), "未闭合括号"))
check("[3] 拒绝多种 say 写法混用",
      refused(with_(say={"any": ["a"], "all": ["b"]}), "any+all 混用"))
check("[3] 拒绝非法 priority", refused(with_(priority="middle"), "priority=middle"))
check("[3] 拒绝非法 on_error", refused(with_(on_error="ignore"), "on_error=ignore"))
check("[3] 拒绝 capability 的非法 op",
      refused(with_(actions=[{"type": "capability", "capability": "音量",
                              "op": "toggle"}]), "op=toggle"))
check("[3] 拒绝 playbook 的 params 不是对象",
      refused(with_(actions=[{"type": "playbook", "name": "截图",
                              "params": "字符串"}]), "params 非 dict"))
check("[3] 拒绝 when.weekday 越界",
      refused(with_(when={"weekday": [9]}), "weekday=9"))
check("[3] 拒绝 when.hour 越界",
      refused(with_(when={"hour": [25]}), "hour=25"))


# ======================================================================
section("[4] say 的四种写法")

RULES_SAY = [
    {"id": "a1", "name": "any", "priority": "first",
     "say": {"any": ["晚安", "睡觉了"]}, "actions": [{"type": "notify", "text": "1"}]},
    {"id": "a2", "name": "all", "priority": "first",
     "say": {"all": ["B站", "视频"]}, "actions": [{"type": "notify", "text": "2"}]},
    {"id": "a3", "name": "regex", "priority": "first",
     "say": {"regex": r"^打开(.+?)文件夹$"},
     "actions": [{"type": "open_folder", "path": "{1}"}]},
    {"id": "a4", "name": "prefix", "priority": "first",
     "say": {"prefix": ["立刻", "马上"]}, "actions": [{"type": "notify", "text": "4"}]},
]
for r in RULES_SAY:
    r.update(R.validate_rule(r).value)

CASES = [
    ("晚安", "any", True),
    ("我要睡觉了", "any", True),
    ("B站 视频", "all", True),
    ("B站 音乐", "all", False),
    ("打开下载文件夹", "regex", True),
    ("打开下载", "regex", False),
    ("立刻执行", "prefix", True),
    ("执行立刻", "prefix", False),
]
for text, why, want in CASES:
    hit = R.match_rules(text, "first", RULES_SAY)
    got = (hit is not None) and (hit[0]["name"] == why)
    print(f"    {text!r:20} 期望 {why:6} 命中={got}")
    check(f"[4] {text} 的 {why} 匹配", got == want, f"实际 hit={hit and hit[0]['name']}")

# 数组写法 = any
arr_rule = [{"id": "z", "name": "arr", "priority": "first", "enabled": True,
             "say": ["晚安", "睡觉了"], "actions": [{"type": "notify", "text": "x"}]}]
check("[4] 数组 say 等价于 any",
      R.match_rules("睡觉了", "first", arr_rule) is not None)

# 正则捕获组
hit = R.match_rules("打开下载文件夹", "first", RULES_SAY)
check("[4] 正则捕获组取到「下载」", hit and hit[1] == ["下载"], hit and hit[1])

# 多个捕获组
multi = [{"id": "m", "name": "multi", "priority": "first", "enabled": True,
          "say": {"regex": r"^搜索(\S+)的(\S+)$"},
          "actions": [{"type": "notify", "text": "{1}-{2}"}]}]
hit = R.match_rules("搜索B站的视频", "first", multi)
check("[4] 多个捕获组", hit and hit[1] == ["B站", "视频"], hit and hit[1])


# ======================================================================
section("[5] 占位符替换")

check("[5] {1} 替换", R.fill_action("{1}", ["下载"], "", "打开下载文件夹") == "下载")
check("[5] {2} 替换", R.fill_action("{2}", ["A", "B"], "", "x") == "B")
check("[5] 超出捕获组返回空", R.fill_action("{5}", ["A"], "", "x") == "")
check("[5] {rest} 替换", R.fill_action("{rest}", [], "周杰伦", "B站 视频 周杰伦") == "周杰伦")
check("[5] {text} 替换", R.fill_action("{text}", [], "", "原话") == "原话")
check("[5] 未知占位符原样保留", R.fill_action("{xx}", [], "", "a") == "{xx}")
check("[5] 非字符串原样返回", R.fill_action(123, [], "", "a") == 123)
check("[5] 一条串里多个占位符",
      R.fill_action("{1}-{rest}", ["A"], "R", "t") == "A-R")

# rest 的正确性：去掉触发词后剩下的
rules_rest = [{"id": "rr", "name": "rr", "priority": "first", "enabled": True,
               "say": {"prefix": ["提醒我"]},
               "actions": [{"type": "notify", "text": "{rest}"}]}]
hit = R.match_rules("提醒我买牛奶", "first", rules_rest)
check("[5] prefix 的 rest = 去掉触发词后的文字",
      hit and hit[2] == "买牛奶", hit and hit[2])


# ======================================================================
section("[6] when 条件")

import datetime as dt

wr = [{"id": "w", "name": "w", "priority": "first", "enabled": True,
       "say": ["测试"], "actions": [{"type": "notify", "text": "x"}],
       "when": {"weekday": [1, 2, 3, 4, 5], "hour": [9, 10]}}]

# 构造特定时间点：2026-12-08 是周二（weekday()=1 → 配置里是 2）
tue10 = dt.datetime(2026, 12, 8, 10, 0)
sun10 = dt.datetime(2026, 12, 13, 10, 0)
tue20 = dt.datetime(2026, 12, 8, 20, 0)
check("[6] 周二 10 点命中", R.match_rules("测试", "first", wr, now=tue10) is not None)
check("[6] 周日 10 点不命中", R.match_rules("测试", "first", wr, now=sun10) is None)
check("[6] 周二 20 点不命中", R.match_rules("测试", "first", wr, now=tue20) is None)
check("[6] 没有 when 时永远命中",
      R.match_rules("测试", "first",
                    [{"id": "n", "name": "n", "enabled": True, "priority": "first",
                      "say": ["测试"], "actions": [{"type": "notify", "text": "x"}]}],
                    now=tue20) is not None)


# ======================================================================
section("[7] 优先级 first / last")

pr = [
    {"id": "p1", "name": "第一", "priority": "first", "enabled": True,
     "say": ["音量"], "actions": [{"type": "notify", "text": "first"}]},
    {"id": "p2", "name": "最后", "priority": "last", "enabled": True,
     "say": ["音量"], "actions": [{"type": "notify", "text": "last"}]},
]
for r in pr:
    r.update(R.validate_rule(r).value)

f = R.match_rules("音量调大", "first", pr)
l = R.match_rules("音量调大", "last", pr)
print(f"    first → {f and f[0]['name']} ｜ last → {l and l[0]['name']}")
check("[7] first 只命中 first 组", f and f[0]["name"] == "第一")
check("[7] last 只命中 last 组", l and l[0]["name"] == "最后")
check("[7] 两个组互不干扰", f[0]["id"] != l[0]["id"])

# 同组内按文件顺序取第一条
multi_first = [
    {"id": "m1", "name": "前", "priority": "first", "enabled": True,
     "say": ["测试"], "actions": [{"type": "notify", "text": "1"}]},
    {"id": "m2", "name": "后", "priority": "first", "enabled": True,
     "say": ["测试"], "actions": [{"type": "notify", "text": "2"}]},
]
check("[7] 同组取文件里靠前的那条",
      R.match_rules("测试", "first", multi_first)[0]["name"] == "前")


# ======================================================================
section("[8] enabled 开关")

off = [{"id": "o", "name": "关掉的", "priority": "first", "enabled": False,
        "say": ["测试"], "actions": [{"type": "notify", "text": "x"}]}]
check("[8] enabled=false 不命中", R.match_rules("测试", "first", off) is None)
off[0]["enabled"] = True
check("[8] 打开 enabled 后命中", R.match_rules("测试", "first", off) is not None)


# ======================================================================
section("[9] 多动作执行（全部 dry）")

rule_ok = R.validate_rule({
    "id": "x1", "name": "两个动作", "say": ["go"], "on_error": "continue",
    "actions": [{"type": "notify", "text": "一"},
                {"type": "playbook", "name": "截图"}],
}).value

res = R.execute_rule(rule_ok, [], "", "go", APPS, BOOKS, dry=True)
print(f"    ok={res.ok} value={res.value!r}")
for a in res.detail["actions"]:
    print(f"      {a['index']}. {a['type']:10} ok={a['ok']} {a['message']}")
check("[9] 两个动作都执行了", len(res.detail["actions"]) == 2)
check("[9] 全部成功", res.ok is True, res.error)
check("[9] detail 带序号", [a["index"] for a in res.detail["actions"]] == [1, 2])
check("[9] dry 不写系统，消息带 [dry]",
      all("[dry]" in a["message"] for a in res.detail["actions"]))
check("[9] detail 里记录了 rule id", res.detail.get("rule") == "x1")

# 动作顺序 = 数组顺序
order_rule = R.validate_rule({
    "name": "顺序", "say": ["x"],
    "actions": [{"type": "notify", "text": "A"},
                {"type": "notify", "text": "B"},
                {"type": "notify", "text": "C"}],
}).value
res2 = R.execute_rule(order_rule, [], "", "x", APPS, BOOKS, dry=True)
labels = [a["label"] for a in res2.detail["actions"]]
print(f"    顺序：{labels}")
check("[9] 按数组顺序执行",
      labels == ["弹通知「A」", "弹通知「B」", "弹通知「C」"], labels)


# ======================================================================
section("[10] on_error：continue / stop")

# 第一个动作失败（不存在的剧本），第二个是通知
fail_first = R.validate_rule({
    "name": "continue 测试", "say": ["x"], "on_error": "continue",
    "actions": [{"type": "playbook", "name": "根本不存在的剧本"},
                {"type": "notify", "text": "还是执行了"}],
}).value
res = R.execute_rule(fail_first, [], "", "x", APPS, BOOKS, dry=True)
print(f"    continue: 执行了 {len(res.detail['actions'])} 个动作, ok={res.ok}")
check("[10] continue：两个动作都被尝试", len(res.detail["actions"]) == 2)
check("[10] continue：整体算失败", res.ok is False)
check("[10] continue：第二个动作确实跑了",
      res.detail["actions"][1]["ok"] is True)

fail_stop = R.validate_rule({
    "name": "stop 测试", "say": ["x"], "on_error": "stop",
    "actions": [{"type": "playbook", "name": "根本不存在的剧本"},
                {"type": "notify", "text": "不该执行"}],
}).value
res = R.execute_rule(fail_stop, [], "", "x", APPS, BOOKS, dry=True)
print(f"    stop: 执行了 {len(res.detail['actions'])} 个动作, ok={res.ok}")
check("[10] stop：只执行到失败那一步", len(res.detail["actions"]) == 1)
check("[10] stop：整体算失败", res.ok is False)

# 空动作列表
check("[10] 没有动作时返回失败",
      R.execute_rule({"actions": []}, [], "", "x", APPS, BOOKS, dry=True).ok is False)


# ======================================================================
section("[11] 占位符在多动作里生效")

ph_rule = R.validate_rule({
    "name": "占位符", "say": {"regex": r"^提醒我(.+)$"},
    "actions": [{"type": "notify", "text": "收到：{1}"},
                {"type": "notify", "text": "原话：{text}"}],
}).value
res = R.execute_rule(ph_rule, ["买牛奶"], "", "提醒我买牛奶", APPS, BOOKS, dry=True)
msgs = [a["message"] for a in res.detail["actions"]]
print(f"    {msgs}")
check("[11] {1} 替换进第一个动作", "买牛奶" in msgs[0], msgs[0])
check("[11] {text} 替换进第二个动作", "提醒我买牛奶" in msgs[1], msgs[1])
# 关键：原始规则对象不能被改动
check("[11] 执行后原始规则里的 {1} 还在",
      ph_rule["actions"][0]["text"] == "收到：{1}",
      ph_rule["actions"][0]["text"])


# ======================================================================
section("[12] 文件读写")

tmpdir = tempfile.mkdtemp(prefix="rules_test_")
tmp = os.path.join(tmpdir, "routes.json")

# 不存在的文件 → []
check("[12] 文件不存在返回 []", R.load_rules(tmp) == [])

sample = [
    R.validate_rule({
        "id": "r001", "name": "晚安", "say": ["晚安"],
        "actions": [{"type": "notify", "text": "晚安"},
                    {"type": "playbook", "name": "截图"}],
    }).value,
    R.validate_rule({
        "id": "r002", "name": "开站", "priority": "last",
        "say": {"regex": r"^打开(.+?)文件夹$"},
        "actions": [{"type": "open_folder", "path": "{1}"}],
    }).value,
]
sr = R.save_rules(sample, tmp)
print(f"    save ok={sr.ok} count={sr.detail.get('count')}")
check("[12] save_rules 成功", sr.ok is True, sr.error)
check("[12] 文件真的写出来了", os.path.isfile(tmp))

# 读回来
back = R.load_rules(tmp)
check("[12] 读回两条", len(back) == 2, len(back))
check("[12] 内容一致", back[0]["name"] == "晚安" and back[1]["name"] == "开站")
check("[12] 动作数量保持", len(back[0]["actions"]) == 2)

# 无 BOM
with open(tmp, "rb") as f:
    head = f.read(3)
check("[12] 写入不带 BOM", head != b"\xef\xbb\xbf", head)
# 是合法 UTF-8 JSON
with open(tmp, "r", encoding="utf-8") as f:
    parsed = json.load(f)
check("[12] 是合法 JSON", isinstance(parsed, dict) and "rules" in parsed)
check("[12] 带 version", parsed.get("version") == 1)

# 兼容 BOM（用户用记事本改过）
with open(tmp, "w", encoding="utf-8-sig", newline="\n") as f:
    f.write(json.dumps({"version": 1, "rules": sample}, ensure_ascii=False))
bom_back = R.load_rules(tmp)
check("[12] 能读带 BOM 的文件", len(bom_back) == 2, len(bom_back))

# 坏文件 → 降级成 []
with open(tmp, "w", encoding="utf-8") as f:
    f.write("{这不是 json")
check("[12] 坏 JSON 返回 []", R.load_rules(tmp) == [])

# 保存非法规则 → 拒绝且不覆盖原文件
with open(tmp, "w", encoding="utf-8") as f:
    f.write(json.dumps({"version": 1, "rules": sample}, ensure_ascii=False))
before = open(tmp, encoding="utf-8").read()
bad = R.save_rules([{"name": "", "say": [], "actions": []}], tmp)
check("[12] 保存非法规则被拒", bad.ok is False)
check("[12] 被拒时原文件没被改", open(tmp, encoding="utf-8").read() == before)

# 缺 id 自动补
auto = [R.validate_rule({"name": "无id", "say": ["a"],
                         "actions": [{"type": "notify", "text": "x"}]}).value]
sr = R.save_rules(auto, tmp)
check("[12] 缺 id 时自动补", sr.ok and sr.value[0].get("id"), sr.error)
check("[12] 自动 id 形如 r001", str(sr.value[0]["id"]).startswith("r"))

# 重复 id 被拒
dup = [
    R.validate_rule({"id": "same", "name": "a", "say": ["1"],
                     "actions": [{"type": "notify", "text": "x"}]}).value,
    R.validate_rule({"id": "same", "name": "b", "say": ["2"],
                     "actions": [{"type": "notify", "text": "y"}]}).value,
]
check("[12] 重复 id 被拒", R.save_rules(dup, tmp).ok is False)

# 原子写：目录里不该留下 .rules_ 临时文件
leftovers = [f for f in os.listdir(tmpdir) if f.startswith(".rules_")]
check("[12] 没有残留临时文件", not leftovers, leftovers)

# 清理
try:
    for f in os.listdir(tmpdir):
        os.unlink(os.path.join(tmpdir, f))
    os.rmdir(tmpdir)
except OSError:
    pass


# ======================================================================
section("[13] 分组归属")

print(f"    GROUP_OF = {R.GROUP_OF}")
for t, want in [("open_url", "打开"), ("open_app", "打开"), ("open_folder", "打开"),
                ("open_file", "打开"),
                ("search", "搜索"), ("capability", "控制"), ("key", "控制"),
                ("input", "控制"), ("playbook", "剧本"), ("notify", "提醒")]:
    check(f"[13] {t} 归到「{want}」", R.GROUP_OF.get(t) == want, R.GROUP_OF.get(t))

check("[13] 五组顺序固定", R.GROUP_ORDER == ("打开", "搜索", "控制", "剧本", "提醒"))

# 多动作归到第一个动作的组
multi = R.normalize_rule({"name": "m", "say": ["a"],
                          "actions": [{"type": "notify", "text": "x"},
                                      {"type": "open_url", "url": "u"}]})
check("[13] 多动作归第一个动作的组（提醒）",
      R.group_of_rule(multi) == "提醒", R.group_of_rule(multi))
multi2 = R.normalize_rule({"name": "m2", "say": ["a"],
                           "actions": [{"type": "search", "site": "s", "query": "q"},
                                       {"type": "notify", "text": "x"}]})
check("[13] 多动作归第一个动作的组（搜索）",
      R.group_of_rule(multi2) == "搜索", R.group_of_rule(multi2))


# ======================================================================
section("[14] match_rules 的健壮性")

check("[14] rules=None 时自动 load_rules（工作区是空表）",
      R.match_rules("晚安", "first") is None)
check("[14] 空列表不炸", R.match_rules("x", "first", []) is None)
check("[14] 非列表不炸", R.match_rules("x", "first", "不是列表") is None)
check("[14] 列表里混入非 dict 不炸",
      R.match_rules("x", "first", [None, 1, "s", {"name": "a"}]) is None)
check("[14] 空文本不命中", R.match_rules("", "first", RULES_SAY) is None)

# describe_* 给前端用，不能抛
d = R.describe_say({"any": ["a", "b"]})
check("[14] describe_say 返回 kind/items/text",
      d.get("kind") == "any" and d.get("items") == ["a", "b"])
a = R.describe_action({"type": "open_app", "app": "记事本"})
check("[14] describe_action 带 group 与 label",
      a.get("group") == "打开" and "记事本" in a.get("label", ""))
check("[14] describe_action 容错非 dict", isinstance(R.describe_action(None), dict))


# ======================================================================
section("[15] open_file：白名单 / 参数 / dry 不真打开 / 文件不存在")

# ---- 白名单：和 ACTION_PARAMS / ACTION_REQUIRED / GROUP_OF 同源 ----
check("[15] ACTION_TYPES 含 open_file", "open_file" in R.ACTION_TYPES)
check("[15] ACTION_PARAMS 只有 path",
      R.ACTION_PARAMS.get("open_file") == ("path",),
      R.ACTION_PARAMS.get("open_file"))
check("[15] ACTION_REQUIRED 是 path",
      R.ACTION_REQUIRED.get("open_file") == ("path",))
check("[15] 归到「打开」组", R.GROUP_OF.get("open_file") == "打开")
check("[15] 白名单里没有 run_script", "run_script" not in R.ACTION_TYPES)


_NO_PATH = object()   # 哨兵：表示「整个 path 字段都不写」


def open_file_rule(path=_NO_PATH):
    """按 open_file 动作拼一条规则；path 传缺省值表示「整个字段都不写」。"""
    act = {"type": "open_file"}
    if path is not _NO_PATH:
        act["path"] = path
    return {"name": "打开文件测试", "say": ["打开文件"], "actions": [act]}


# ---- 参数校验：有 path 才过，缺失 / 空串 / 纯空白 / None 全拒 ----
vr = R.validate_rule(open_file_rule(r"D:\文档\周报.pdf"))
print(f"    合法路径 ok={vr.ok} error={vr.error!r}")
check("[15] 带 path 的 open_file 规则通过校验", vr.ok is True, vr.error)
check("[15] 校验后保留 path",
      vr.value["actions"][0].get("path") == r"D:\文档\周报.pdf",
      vr.value["actions"][0].get("path"))

for bad_path, why in [(_NO_PATH, "缺 path 字段"), ("", "空串"), ("   ", "纯空白"),
                      (None, "None")]:
    r = R.validate_rule(open_file_rule(bad_path))
    print(f"    {why:14} ok={r.ok} err={r.error[:46]!r}")
    check(f"[15] {why}被拒", r.ok is False, r.error)


# ---- dry 不真打开 ----
# 用临时文件 + 把 os.startfile 打桩成「只记账」的假函数：
#   ① dry 一旦漏到真执行分支，桩会记下调用，测试立刻能抓到；
#   ② 非 dry 分支也靠这个桩验证「确实走到了 os.startfile」，但不会真拉起程序。
tmpdir = tempfile.mkdtemp(prefix="rules_openfile_")
tf = os.path.join(tmpdir, "开门测试.txt")
with open(tf, "w", encoding="utf-8") as f:
    f.write("open_file dry test\n")

opened = []
_real_startfile = getattr(R.os, "startfile", None)


def _fake_startfile(path, *a, **k):
    opened.append(path)


R.os.startfile = _fake_startfile
try:
    dry_rule = R.validate_rule({
        "id": "of1", "name": "打开文件", "say": ["打开文件"],
        "actions": [{"type": "open_file", "path": tf}],
    }).value
    res = R.execute_rule(dry_rule, [], "", "打开文件", APPS, BOOKS, dry=True)
    a = res.detail["actions"][0]
    print(f"    dry: ok={res.ok} action_ok={a['ok']} msg={a['message']!r}")
    check("[15] 存在的文件 dry 返回 True", res.ok is True and a["ok"] is True, a["message"])
    check("[15] dry 消息带 [dry] 且写明文件",
          "[dry]" in a["message"] and "打开文件" in a["message"], a["message"])
    check("[15] dry 后 os.startfile 没被调用", opened == [], opened)
    check("[15] dry 后临时文件仍在", os.path.isfile(tf))

    # 占位符 {1} 填进来的路径也要能被 dry 预检
    ph_rule = R.validate_rule({
        "id": "of2", "name": "打开文件（捕获）", "say": {"regex": r"^打开文件(.+)$"},
        "actions": [{"type": "open_file", "path": "{1}"}],
    }).value
    res_ph = R.execute_rule(ph_rule, [tf], "", "打开文件" + tf, APPS, BOOKS, dry=True)
    a_ph = res_ph.detail["actions"][0]
    print(f"    dry+占位符: ok={res_ph.ok} msg={a_ph['message']!r}")
    check("[15] {1} 占位符路径 dry 也能命中", res_ph.ok is True, a_ph["message"])
    check("[15] 占位符 dry 同样没真打开", opened == [], opened)

    # 文件不存在：dry 预检必须返回 False，并说明是哪个文件
    missing = os.path.join(tmpdir, "根本不存在.txt")
    missing_rule = R.validate_rule({
        "id": "of3", "name": "打开缺失文件", "say": ["打开缺失文件"],
        "actions": [{"type": "open_file", "path": missing}],
    }).value
    res_missing = R.execute_rule(missing_rule, [], "", "打开缺失文件",
                                 APPS, BOOKS, dry=True)
    a_m = res_missing.detail["actions"][0]
    print(f"    dry 缺失: ok={res_missing.ok} action_ok={a_m['ok']} msg={a_m['message']!r}")
    check("[15] 文件不存在时 dry 返回 False",
          res_missing.ok is False and a_m["ok"] is False, a_m["message"])
    check("[15] 文件不存在有明确提示", "文件不存在" in a_m["message"], a_m["message"])
    check("[15] 文件不存在时没调用 os.startfile", opened == [], opened)

    # 非 dry 分支（打桩）：存在 → 调 os.startfile；不存在 → 返回 False 且不调
    res_real = R.execute_rule(dry_rule, [], "", "打开文件", APPS, BOOKS, dry=False)
    a_r = res_real.detail["actions"][0]
    print(f"    非 dry 存在: ok={res_real.ok} msg={a_r['message']!r} opened={opened}")
    check("[15] 非 dry 存在的文件会调用 os.startfile（打桩）",
          res_real.ok is True and opened == [tf], (a_r["message"], opened))

    opened.clear()
    res_real_missing = R.execute_rule(missing_rule, [], "", "打开缺失文件",
                                      APPS, BOOKS, dry=False)
    a_rm = res_real_missing.detail["actions"][0]
    print(f"    非 dry 缺失: ok={res_real_missing.ok} msg={a_rm['message']!r} opened={opened}")
    check("[15] 非 dry 缺失文件返回 False",
          res_real_missing.ok is False and a_rm["ok"] is False, a_rm["message"])
    check("[15] 非 dry 缺失文件不调用 os.startfile", opened == [], opened)
finally:
    if _real_startfile is not None:
        R.os.startfile = _real_startfile
    else:
        delattr(R.os, "startfile")
    try:
        os.unlink(tf)
        os.rmdir(tmpdir)
    except OSError:
        pass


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
sys.exit(0)
