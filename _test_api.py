import os
# -*- coding: utf-8 -*-
"""voicecore.api 工具接口测试

全部 dry=True，不碰真实硬件。
"""
import sys
import io

# 可移植：用本文件所在目录，clone 到别处也能跑
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from voicecore.api import VoiceAPI
from voicecore.result import Result, E

passed = failed = 0


def check(desc, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL {desc}")


print("=" * 70)
print("工具接口 VoiceAPI 测试")
print("=" * 70)

api = VoiceAPI(dry=True)

# ---------------------------------------------------------------- 1. 构造
print("\n[1] 构造与状态")
check("构造失败", api is not None)
st = api.status()
check("status 不是 dict", isinstance(st, dict))
for k in ("apps", "search_sites", "capabilities", "playbooks", "dry", "volume"):
    check(f"status 缺字段 {k}", k in st)
check("dry 没有传递", st["dry"] is True)
check("应用数为 0", st["apps"] > 0)
check("搜索站点为 0", st["search_sites"] > 0)
check("剧本为 0", st["playbooks"] > 0)

# ---------------------------------------------------------------- 2. launch
print("\n[2] launch")
r = api.launch("记事本")
check("launch 不返回 Result", isinstance(r, Result))
check("launch 失败", r.ok)
check("launch value 不对", r.value == "记事本")
check("launch detail.action 不对", r.detail.get("action") == "launch")

r = api.launch("")
check("空应用名应失败", not r.ok)
check("空应用名错误码不对", r.code == E.APP_NOT_FOUND)

r = api.launch("这个应用绝对不存在xyz")
check("不存在的应用应失败", not r.ok)

# ---------------------------------------------------------------- 3. search
print("\n[3] search")
r = api.search("看B站", "周杰伦")
check("search 失败", r.ok)
check("search URL 不对", "bilibili.com" in (r.value or ""))
check("search 关键词未编码", "%E5%91%A8%E6%9D%B0%E4%BC%A6" in (r.value or ""))
check("search detail.site 不对", r.detail.get("site") == "看B站")

# 别名
r = api.search("b站", "测试")
check("别名 b站 搜索失败", r.ok)
r = api.search("哔哩哔哩", "测试")
check("别名 哔哩哔哩 搜索失败", r.ok)

# 分类
r = api.search("看B站", "高数", "视频")
check("分类搜索失败", r.ok)
check("分类未生效（应含 /video）", "/video" in (r.value or ""))
r = api.search("看B站", "进击的巨人", "番剧")
check("番剧分类未生效", "/bangumi" in (r.value or ""))

# 错误分类
r = api.search("看B站", "x", "不存在的分类")
check("不存在的分类应失败", not r.ok)
check("错误分类提示不含可选列表", "可选" in (r.error or ""))

# 不存在的平台
r = api.search("不存在的站点xyz", "测试")
check("不存在的平台应失败", not r.ok)
check("平台错误码不对", r.code == E.SEARCH_NO_SITE)

# 空关键词
r = api.search("看B站", "")
check("空关键词应失败", not r.ok)

# 多平台
for site in ("看抖音", "看爱奇艺", "看YouTube", "听网易云", "搜百度"):
    r = api.search(site, "测试")
    check(f"平台 {site} 搜索失败", r.ok)

# ---------------------------------------------------------------- 4. 音量
print("\n[4] 音量")
r = api.set_volume(60)
check("set_volume 失败", r.ok)
cap = api.list_capabilities()
vol = [c for c in cap if c["name"] == "音量"][0]
check("音量未变成 60", vol["value"] == 60)

r = api.volume_up(10)
check("volume_up 失败", r.ok)
vol = [c for c in api.list_capabilities() if c["name"] == "音量"][0]
check("volume_up 后不是 70", vol["value"] == 70)

r = api.volume_down(20)
check("volume_down 失败", r.ok)
vol = [c for c in api.list_capabilities() if c["name"] == "音量"][0]
check("volume_down 后不是 50", vol["value"] == 50)

# 上限截断
r = api.set_volume(999)
check("超上限应成功但截断", r.ok)
vol = [c for c in api.list_capabilities() if c["name"] == "音量"][0]
check("超上限未截断到 100", vol["value"] == 100)

# ---------------------------------------------------------------- 5. 能力表
print("\n[5] set_level")
r = api.set_level("音量", "set", 40)
check("set_level set 失败", r.ok)
r = api.set_level("音量", "increase", 5)
check("set_level increase 失败", r.ok)
r = api.set_level("不存在的能カ", "increase", 5)
check("不存在的能力应失败", not r.ok)
check("能力错误码不对", r.code == E.CAP_NO_EXECUTOR)

# ---------------------------------------------------------------- 6. 其它操作
print("\n[6] press / notify / stop / playbook")
for name, fn in [
    ("press", lambda: api.press("^s")),
    ("notify", lambda: api.notify("测试")),
    ("stop", lambda: api.stop()),
    ("playbook 截图", lambda: api.playbook("截图")),
    ("playbook 不存在", lambda: api.playbook("不存在的剧本xyz")),
]:
    r = fn()
    check(f"{name} 不返回 Result", isinstance(r, Result))
    print(f"    {name:<18} ok={r.ok!s:<5} code={r.code or '-'}")

check("不存在的剧本应失败", not api.playbook("不存在的剧本xyz").ok)

# ---------------------------------------------------------------- 7. run_text
print("\n[7] run_text（模糊入口）")
for text, want_ok in [
    ("打开记事本", True),
    ("搜B站 周杰伦", True),
    ("音量调到70", True),
    ("今天天气不错", False),
]:
    r = api.run_text(text)
    check(f"run_text 结果不符: {text} ok={r.ok}", r.ok == want_ok)
    print(f"    {text:<16} ok={r.ok!s:<5} tier={r.detail.get('tier')}")

r = api.run_text("")
check("空文本应失败", not r.ok)
check("空文本错误码不对", r.code == E.ASR_EMPTY)

# ---------------------------------------------------------------- 8. 查询方法
print("\n[8] 查询")
apps = api.list_apps()
check("list_apps 为空", len(apps) > 0)
check("list_apps 含注释键", not any(a.startswith("_") for a in apps))

sites = api.list_search_sites()
check("list_search_sites 为空", len(sites) > 0)
check("站点缺 categories 字段", all("categories" in s for s in sites))

caps = api.list_capabilities()
check("list_capabilities 为空", len(caps) > 0)
check("能力缺 executable 字段", all("executable" in c for c in caps))

books = api.list_playbooks()
check("list_playbooks 为空", len(books) > 0)

# ---------------------------------------------------------------- 9. 不改变全局状态
print("\n[9] 隔离性")
api2 = VoiceAPI(dry=True)
check("新建实例失败", api2 is not None)
check("两个实例的配置不一致（load_apps 应返回等价内容）", api2.apps.keys() == api.apps.keys())

# ---------------------------------------------------------------- 10. 错误不抛异常
print("\n[10] 异常安全（失败应返回 Result，不抛）")
bad_calls = [
    lambda: api.launch(None),
    lambda: api.search(None, None),
    lambda: api.set_level(None, "increase"),
    lambda: api.set_volume("abc"),
    lambda: api.press(None),
    lambda: api.run_text(None),
]
for i, fn in enumerate(bad_calls):
    try:
        r = fn()
        check(f"第 {i} 个坏调用未返回 Result", isinstance(r, Result))
    except Exception as e:
        check(f"第 {i} 个坏调用抛异常: {type(e).__name__}: {e}", False)

print("\n" + "=" * 70)
print(f"通过 {passed} 项 / 失败 {failed} 项")
print("=" * 70)
sys.exit(0 if failed == 0 else 1)
