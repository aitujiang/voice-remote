import os
# -*- coding: utf-8 -*-
"""Tier 1.3 准 API 搜索的单元测试"""
import sys, io
# 可移植：用本文件所在目录，clone 到别处也能跑
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
import launcher as L

apps = L.load_apps()
passed = failed = 0

def check(desc, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  ❌ {desc}")

print("=" * 70)
print("Tier 1.3 准 API 搜索测试")
print("=" * 70)

# --- 1. 各种说法都能解析 ---
forms = [
    "搜B站 周杰伦", "在B站搜周杰伦", "B站搜视频 高数",
    "搜B站番剧 进击的巨人", "搜B站直播 学习", "在哔哩哔哩搜up主罗翔",
    "哔哩哔哩搜索周杰伦", "搜索B站 原神", "搜一下B站 测试",
]
for f in forms:
    n, u, w = L.match_search(f, apps)
    check(f"解析失败: {f}  ({w})", u is not None)
    check(f"URL 不含 keyword: {f}", u and "keyword=" in u)
    check(f"URL 不以 http 开头: {f}", u and u.startswith("http"))

# --- 2. 类型能被正确识别 ---
type_cases = [
    ("搜B站番剧 进击的巨人", "bangumi"),
    ("搜B站直播 学习",      "live"),
    ("搜B站视频 高数",      "video"),
    ("在哔哩哔哩搜up主罗翔", "upuser"),
    ("搜B站 周杰伦",        "all"),
]
for text, want in type_cases:
    _n, u, _w = L.match_search(text, apps)
    check(f"类型错误 {text} 期望 {want}, 实际 {u}", u and want in u)

# --- 3. 关键词正确编码 ---
_n, u, _w = L.match_search("搜B站 周杰伦", apps)
check("关键词未编码为 %E5%91%A8", u and "%E5%91%A8" in u)

# --- 4. 非搜索指令不能被误判 ---
non_search = ["看B站", "打开记事本", "打开桌面", "今天天气不错",
              "写作业", "点击确定", "回桌面", "保存"]
for t in non_search:
    _n, u, w = L.match_search(t, apps)
    check(f"误判为搜索: {t}", u is None)

# --- 5. 缺关键词要报明确错误 ---
for t in ["搜B站", "在B站搜"]:
    _n, u, w = L.match_search(t, apps)
    check(f"缺关键词未报错: {t}", u is None)
    check(f"缺关键词提示不对: {t} -> {w}", "关键词" in w)

# --- 6. 未配 search 的平台不能搜索 ---
# （网易云/QQ音乐等已在新版本接入，改用真正没配的做个对照）
_n, u, w = L.match_search("搜记事本 测试", apps)
check("未配置的平台被当成搜索了", u is None)

# --- 6b. 新接入的平台都能搜 ---
new_platforms = [
    ("搜抖音 教程", "douyin.com"),
    ("搜爱奇艺 狂飙", "iqiyi.com"),
    ("搜腾讯视频 三体", "v.qq.com"),
    ("搜优酷 甄嬛传", "youku.com"),
    ("搜芒果 快乐大本营", "mgtv.com"),
    ("搜西瓜 纪录片", "ixigua.com"),
    ("搜YouTube 教程", "youtube.com"),
    ("搜知乎 什么是电场", "zhihu.com"),
    ("搜微博 热搜", "weibo.com"),
    ("搜百度 圆的面积", "baidu.com"),
    ("搜快手 做饭", "kuaishou.com"),
    ("搜小红书 高中笔记", "xiaohongshu.com"),
    ("搜网易云 晴天", "music.163.com"),
    ("搜QQ音乐 七里香", "y.qq.com"),
    ("搜酷狗 稻香", "kugou.com"),
    ("搜酷我 光年之外", "kuwo.cn"),
]
for text, host in new_platforms:
    _n, u, _w = L.match_search(text, apps)
    check(f"新平台搜索失败: {text}", u is not None)
    if u:
        check(f"URL 域名不对: {text} 期望 {host} 实际 {u}", host in u)

# --- 7. Tier 优先级：搜索必须在应用匹配之前 ---
books = L.load_playbooks()
for t in ["搜B站 周杰伦", "在B站搜番剧 进击的巨人"]:
    r = L.route(t, apps, books, dry=True)
    check(f"优先级错误: {t} 走了 tier={r.tier}", r.tier == 1.3)

# --- 8. 原有功能不受影响 ---
expect = [("看B站", 1), ("打开记事本", 1), ("打开桌面", 1.7),
          ("点击确定", 1.5), ("今天天气不错", None)]
for t, want in expect:
    r = L.route(t, apps, books, dry=True)
    check(f"回归: {t} 期望 tier={want} 实际={r.tier}", r.tier == want)

# --- 9. RouteResult 结构正确 ---
r = L.route("搜B站 周杰伦", apps, books, dry=True)
d = r.as_dict()
for k in ("ok", "tier", "matched", "reason", "message", "elapsed", "text", "dry"):
    check(f"RouteResult 缺字段 {k}", k in d)
check("tier 不是 1.3", r.tier == 1.3)
check("matched 不是 看B站", r.matched == "看B站")

# --- 10. emit=None 静默 ---
import contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    L.route("搜B站 周杰伦", apps, books, dry=True)
check("emit=None 仍有输出", buf.getvalue() == "")

# ======================================================================
# 11. 自然说法（宽松解析）—— 精确断言「关键词 + 类型」
# ======================================================================
from urllib.parse import unquote

def parse(text):
    _n, u, _w = L.match_search(text, apps)
    if not u:
        return None, None
    q = unquote(u.split("keyword=")[-1]) if "keyword=" in u else None
    p = u.split("?")[0].replace("https://search.bilibili.com/", "") or "all"
    return p, q

natural = [
    # (说法, 期望类型, 期望关键词)   "" 和 "all" 等价，都表示全部类型
    ("帮我在B站搜一下周杰伦的歌", "all",   "周杰伦"),
    ("我想看B站上周杰伦的视频",   "video", "周杰伦"),
    ("给我找找B站的周杰伦",       "all",   "周杰伦"),
    ("B站周杰伦",                "all",   "周杰伦"),
    ("帮我搜B站罗翔",             "all",   "罗翔"),
    ("我想听B站周杰伦的歌",       "all",   "周杰伦"),
    ("B站找找高数",               "all",   "高数"),
    ("哔哩哔哩搜视频 高数",       "video", "高数"),
]
for text, want_cat, want_q in natural:
    cat, q = parse(text)
    check(f"自然说法解析失败: {text}", cat is not None)
    if cat is not None:
        check(f"类型错 {text}: 期望 {want_cat!r} 实际 {cat!r}", cat == want_cat)
        check(f"关键词错 {text}: 期望 {want_q!r} 实际 {q!r}", q == want_q)

# ======================================================================
# 12. 不能把歌名/剧名剥残（回归保护）
# ======================================================================
no_strip = [
    ("搜B站 想要的未来",     "想要的未来"),
    ("搜B站 我要我们在一起", "我要我们在一起"),
    ("搜B站 想见你",         "想见你"),
    ("搜B站 我的世界",       "我的世界"),
    ("搜B站 来看我们的演唱会", "来看我们的演唱会"),
    ("搜B站 看了一下",       "看了一下"),
]
for text, want_q in no_strip:
    _cat, q = parse(text)
    check(f"关键词被剥残: {text} → {q!r}（应为 {want_q!r}）", q == want_q)

# ======================================================================
# 13. 多词关键词保留
# ======================================================================
for text, want_q in [("搜B站 周杰伦 晴天", "周杰伦晴天"),
                     ("B站搜一下 陈奕迅 十年", "陈奕迅十年")]:
    _cat, q = parse(text)
    check(f"多词被丢: {text} → {q!r}（应为 {want_q!r}）", q == want_q)

print("=" * 70)
print(f"通过 {passed} 项 / 失败 {failed} 项")
# --- 7. 「打开B站搜索xx」这种说法：动作动词「打开」不能被带进关键词 ---
_open_cases = [
    "打开b站搜索我的世界",
    "打开b站搜我的世界",
    "打开b站 我的世界",
    "帮我打开b站搜索我的世界",
]
for t in _open_cases:
    _n, u, w = L.match_search(t, apps)
    check(f"打开类说法没解析出结果: {t} ({w})", u is not None)
    check(f"「打开」被带进关键词: {t} -> {w}", u and "%E6%89%93%E5%BC%80" not in u)
    check(f"关键词不是 我的世界: {t} -> {w}", u and "%E6%88%91%E7%9A%84%E4%B8%96%E7%95%8C" in u)

# --- 7b. 「打开B站」应该是打开首页，不是搜索 ---
_n, u, w = L.match_search("打开B站", apps)
check("打开B站被误判成搜索", u is None)
check(f"打开B站应返回「不是搜索指令」，实际 {w}", w == "不是搜索指令")

# --- 7c. after 侧的「打开」是关键词本身，不能剥 ---
_n, u, w = L.match_search("搜B站 打开", apps)
check("after 侧关键词「打开」被误剥", u and "%E6%89%93%E5%BC%80" in u)
_n, u, w = L.match_search("B站 打开我的世界", apps)
check("after 侧「打开我的世界」被误剥", u and "%E6%89%93%E5%BC%80" in u and "%E6%88%91%E7%9A%84%E4%B8%96%E7%95%8C" in u)

print("=" * 70)
sys.exit(0 if failed == 0 else 1)