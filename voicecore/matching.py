# -*- coding: utf-8 -*-
"""voicecore.matching —— 四层匹配算法（只判断，不执行）
  Tier 1    match_app        应用（精确 > 包含 > 模糊）
  Tier 1.3  match_search     准 API 搜索（「搜B站 周杰伦」）
  Tier 1.5  match_playbook   剧本触发词
  Tier 1.7  index_find       任意应用/文件夹索引
  Tier 2    ai_available / ai_classify  本地 AI 兜底"""

import os
import json
import re
from urllib.parse import quote
from voicecore import config, text
from voicecore import fileindex as FI
from voicecore.event_bus import emit


# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
from voicecore.config import normalize
from voicecore.text import edit_distance, strip_prefix
# ================================================================ Tier 1：应用

def match_app(text, apps):
    raw = normalize(text)
    if not raw:
        return None, "输入为空"
    body = strip_prefix(raw)

    # 第一轮：精确匹配优先（与字典顺序无关）
    for name, cfg in apps.items():
        for cand in [name] + list(cfg.get("aliases", [])):
            c = normalize(cand)
            if c and body == c:
                return name, f"精确匹配「{cand}」"

    # 第二轮：包含匹配，取「被匹配到的词最长」的那个。
    # 否则「希沃授课助手」会被「希沃白板5」的别名「希沃」抢先命中。
    best_in = None
    for name, cfg in apps.items():
        for cand in [name] + list(cfg.get("aliases", [])):
            c = normalize(cand)
            if not c or c not in body:
                continue
            if best_in is None or len(c) > best_in[0]:
                best_in = (len(c), name, cand)
    if best_in:
        return best_in[1], f"包含匹配「{best_in[2]}」"

    best, best_dist, best_cand, best_len = None, 999, None, 0
    for name, cfg in apps.items():
        for cand in [name] + list(cfg.get("aliases", [])):
            c = normalize(cand)
            if not c:
                continue
            d = edit_distance(body, c)
            if d < best_dist:
                best, best_dist, best_cand, best_len = name, d, cand, len(c)

    # 模糊匹配必须够严格：短词不允许错字，长词最多错1个且相似度>=0.6
    if best:
        if best_len <= 2:
            allow = 0
        elif best_len <= 4:
            allow = 1
        else:
            allow = 2
        sim = 1.0 - best_dist / max(len(body), best_len) if max(len(body), best_len) else 0
        if best_dist <= allow and sim >= 0.6:
            return best, f"模糊匹配「{best_cand}」(差{best_dist}字)"
    return None, "无匹配"


# ================================================================ Tier 1.3：搜索

# ================================================================ Tier 1.3：准 API 搜索

# 前置搜索词（按长度降序，先匹配长的）
SEARCH_VERBS = ["搜索", "搜一下", "搜", "查找", "查"]

# 中置搜索词（「在B站搜XXX」「B站搜索XXX」）
SEARCH_MIDDLE = ["搜索", "搜"]

# 允许出现在关键词前的分隔词（「搜B站 周杰伦」里的空格）
_SEP_RE = re.compile(r"^[的:：,，、\s]+")


def _strip_sep(s):
    """去掉关键词前面的分隔符（空格、冒号、逗号等）"""
    return _SEP_RE.sub("", s or "").strip()


def _site_index(apps):
    """建一张「站点别名 → 应用名」的表，别名越长越优先。

    「哔哩哔哩」要优先于「b站」，否则拆名字时会切错。
    """
    idx = []
    for name, cfg in (apps or {}).items():
        if name.startswith("_") or not isinstance(cfg, dict):
            continue
        s = cfg.get("search")
        if not isinstance(s, dict):
            continue
        aliases = set()
        for a in [name] + list(s.get("aliases") or []):
            k = normalize(a)
            if k:
                aliases.add(k)
        for k in aliases:
            idx.append((len(k), k, name))
    idx.sort(key=lambda x: -x[0])
    return idx


def _cut_site(body, site_idx, allow_contain=True):
    """从 body 开头切出站点名。

    返回 (应用名, 剩下的部分) 或 (None, body)。

    allow_contain=True 时也允许站点名出现在中间：
    「搜b站周杰伦」→ body='b站周杰伦'，能找到 'b站'
    """
    for _ln, k, name in site_idx:
        if body.startswith(k):
            return name, body[len(k):]
    if allow_contain:
        for _ln, k, name in site_idx:
            pos = body.find(k)
            if pos > 0:
                return name, body[:pos] + body[pos + len(k):]
    return None, body


def _extra_tails(types):
    """从 types 的键反推出「句尾修饰词」。

    types 里有「视频」「番剧」这类词，用户会说「周杰伦的**视频**」，
    所以除了类型词本身，还要能剥掉「的」「上」这类连接词。
    """
    base = ["的视频", "的动漫", "的番剧", "的直播", "的歌", "的剧",
            "视频", "动漫", "番剧", "直播", "专栏"]
    for t in (types or {}):
        if t:
            base.append("的" + normalize(t))
            base.append(normalize(t))
    # 长的优先，避免「的视频」被「视频」抢先剥导致残留「的」
    return sorted(set(base), key=len, reverse=True)


# 常见「搜索类」意图词。出现在句子里（任意位置）就认为用户想搜东西。
SEARCH_INTENT_WORDS = [
    "搜一下", "搜搜", "搜索", "搜", "找一下", "找找", "查找", "查一下", "查",
    "看看", "想看", "看一下", "想听", "想看看",
]

# 可剥离的噪音词（按长度降序，先剥长的）。
#
# 重要原则：只放**几乎不可能出现在搜索词里**的客套/结构词。
# 像「我」「想」「要」「看」「的」这些单字，在歌名/剧名里太常见
# （「我的世界」「想见你」「我要我们在一起」），一律不能无条件剥。
#
# 另外把「意愿词」单独拆出去：它们在**站点名之前**是噪音（「我想看B站…」），
# 但在**关键词开头**往往是内容（「我要我们在一起」）。见 WILLING_WORDS。
NOISE_WORDS = sorted({
    # 客套/请求（整词，不会出现在歌名里）
    "帮我", "给我", "替我", "帮忙", "麻烦", "能不能", "可不可以",
    "请", "可以",
    # 动作整词
    "找找", "搜搜", "看看", "点开",
    # 方位结构词
    "里面的", "里面",
    # 语气
    "吧", "呗", "呢",
}, key=len, reverse=True)

# 意愿词：只在站点名**之前**当噪音剥，关键词里绝不碰。
# 「我想看B站周杰伦」→「我想看」是噪音；
# 「搜B站 我要我们在一起」→「我要」是歌名的一部分。
#
# 单字「我」「要」「想」也放这里：只在 before 侧剥，
# 解决「我想听B站…」剥掉「想听」后残留「我」的问题。
WILLING_WORDS = sorted({
    "我想", "我要", "想要", "想看", "想听", "想看看",
    "我", "想", "要",
}, key=len, reverse=True)

# 站点名前面的「动作动词」：「打开b站搜索我的世界」「点开B站搜xx」。
# 只在 before 侧剥 —— after 侧的「打开」可能是搜索词本身
# （比如搜的就是「打开」这个词）。
BEFORE_VERBS = sorted({
    "打开", "点开", "启动", "进入", "点进",
}, key=len, reverse=True)

# 剥完噪音后，before 侧可能残留的碎片单字。
# 这些字单独出现在 before 里一定没意义（「帮我搜」→「帮」），
# 只用于 before 侧清理，绝不碰关键词。
RESIDUE_RE = re.compile(r"^[帮给替我为在想找搜看要查的个一上下里来去请()（）\s]+$")


def _clean_residue(s):
    """如果剩下的全是无意义碎片，就清空；否则原样返回。"""
    if not s:
        return s
    if RESIDUE_RE.match(s):
        return ""
    return s


# 只在**关键词首尾**允许剥的弱噪音。
#
# 这些字在歌名里很常见，所以只在边界剥、且只剥一次（_peel_once）。
# 「在」放这里：它能安全剥掉「在B站」的「在」，
# 而「想见你」「我的世界」这类以它们开头的词不受影响。
WEAK_EDGE_WORDS = sorted({
    "上面", "里面", "上", "里", "在",
}, key=len, reverse=True)


def _peel_once(s, words):
    """从 s 的**首尾各剥最多一个**匹配词，不做反复剥离。

    反复剥会把「我的世界」剥成「世界」这类事故。
    这里只处理「帮我…」「…的视频」「上…」这种边界噪音。
    """
    if not s:
        return s
    for w in words:            # words 已按长度降序
        if not w:
            continue
        if s.startswith(w):
            s = s[len(w):]
            break
    for w in words:
        if not w:
            continue
        if s.endswith(w):
            s = s[:-len(w)]
            break
    return s


def _peel(s, words):
    """剥到剥不动为止。

    ⚠ 只对「安全集合」使用：意图词、意愿词（仅 before 侧）、
    以及 NOISE_WORDS 里那些绝不出现在歌名里的整词。

    为什么不能对关键词用：反复剥会把「我的世界」剥成「世界」。
    """
    if not s:
        return s
    prev = None
    while s and s != prev:
        prev = s
        # 每一步都要重新从长到短试一遍，因为剥掉一层后
        # 剩下的可能是另一个更短的噪音词（「给我」→「我」）
        for w in words:
            if not w:
                continue
            if s.startswith(w):
                s = s[len(w):]
                break
            if s.endswith(w):
                s = s[:-len(w)]
                break
        else:
            break          # 一轮下来没有任何词命中 → 真的剥完了
    return s


def _take_cat(s, types, tails):
    """从文本里**摘出类型词**，返回 (类型, 剩余文本)。

    不能等剥噪音时再处理——「视频」「番剧」本身就在尾缀表里，
    先剥就永远拿不到类型了。

    类型词可能：
      · 在开头      「视频周杰伦」
      · 在结尾      「周杰伦的视频」
      · 在中间      「搜视频周杰伦」← 剥掉前面的「搜」后才是开头
    所以在剥掉「的/上」这类连接词之后再试一次。
    """
    names = [(normalize(t), t) for t in (types or {}) if t]
    names.sort(key=lambda x: -len(x[0]))
    for nt, t in names:
        if not nt:
            continue
        if s.startswith(nt):
            return t, s[len(nt):]
        # 「周杰伦的视频」→ 去掉中间的「的」再试
        mid = "的" + nt
        if s.endswith(mid):
            return t, s[:-len(mid)]
        if s.endswith(nt):
            return t, s[:-len(nt)]
        # 「的」夹在中间（「周杰伦的波斯特」这种极少数情况不管）
        if mid in s:
            return t, s.replace(mid, "", 1)
    return "", s


def _find_site_anywhere(text, site_idx):
    """在文本的**任意位置**找站点名（别名长的优先）。

    返回 (应用名, 站点前的部分, 站点后的部分) 或 (None, text, "")。
    """
    for _ln, k, name in site_idx:
        pos = text.find(k)
        if pos >= 0:
            return name, text[:pos], text[pos + len(k):]
    return None, text, ""


def _extract_query(before, after, types, noise):
    """从站点名两侧的部分里，剥出搜索关键词。

    策略（目的是「剥干净但不剥残」）：
      · 站点**之前**的部分（「帮我在」）：反复剥，因为都是客套话
      · 站点**之后**的部分（「上搜一下周杰伦的视频」）：只剥边界，保留内容

    关键词里的单字（我/想/要/看/的）一律不碰，
    否则「我的世界」「想见你」会被剥坏。
    """
    intent = sorted({normalize(w) for w in SEARCH_INTENT_WORDS if w},
                    key=len, reverse=True)

    # ② after：只剥边界（before 已在 build 里反复剥过，这里保持原样）
    a = after or ""
    for _ in range(3):
        old = a
        a = _peel_once(a, intent)
        a = _peel_once(a, noise)
        a = _peel_once(a, WEAK_EDGE_WORDS)
        a = _peel_once(a, _extra_tails(types))   # 的视频 / 的歌
        if a == old:
            break
    b = before or ""

    query = (b + a).strip()
    # 关键词首尾的「的」是连接词残留（「B站的周杰伦」「想要的未来」→ 开头的「的」）
    # 只剥首尾，不动中间的「我的世界」
    for _ in range(2):
        if query.startswith("的"):
            query = query[1:]
        if query.endswith("的"):
            query = query[:-1]
    query = query.strip()
    return query


def _split_cat_from(text, types):
    """从文本里切出「类型」，返回 (类型, 剩余)。

    「视频周杰伦」→ ('视频','周杰伦')
    「周杰伦视频」→ ('','周杰伦视频')  ← 只在开头切，避免误伤歌名
    """
    names = [t for t in (types or {}) if t]
    names.sort(key=len, reverse=True)
    for t in names:
        nt = normalize(t)
        if nt and text.startswith(nt):
            return t, text[len(nt):]
    return "", text


def match_search(text, apps):
    """Tier 1.3：把自然说法解析成 (app_name, url, how)。

    返回 (app_name, url, how)；不匹配返回 (None, None, 原因)。

    支持的说法（不要求固定句式）：
        搜B站 周杰伦
        在B站搜周杰伦
        帮我搜一下B站周杰伦
        我想看B站上周杰伦的视频
        给我找找B站的周杰伦
        B站周杰伦
        哔哩哔哩搜视频 高数
        搜B站番剧 进击的巨人

    判断思路（不做语法分析）：
        句子 = 一堆噪音 + 平台名 + 搜索词
        只要在任意位置找到「平台名」，把两边噪音剥掉，剩下的就是搜索词。

    设计要点：
      · 只认 apps.json 里配了 search 字段的应用，没配的一概不认
      · 关键词不做 fuzzy —— 搜错就是搜错，比乱开窗口好
      · 必须有搜索意图（出现「搜/找/查/想看/看看」等词）或「平台名+关键词」的裸写法，
        避免「打开B站」被误当成搜索
    """
    raw = normalize(text)
    if not raw:
        return None, None, "输入为空"

    site_idx = _site_index(apps)
    if not site_idx:
        return None, None, "没有应用配置 search"

    noise = NOISE_WORDS

    def build(name, before, after):
        """用站点名两侧的剩余文本抽关键词，生成 URL"""
        types = apps[name].get("search", {}).get("types") or {}
        tails = _extra_tails(types)
        intent = sorted({normalize(w) for w in SEARCH_INTENT_WORDS if w},
                        key=len, reverse=True)

        # ① before 几乎一定是噪音（「帮我」「我想看」「在」），可以反复剥
        # 循环剥：「帮我打开b站」先剥「帮我」→ 下一轮剥「打开」。
        pb = before or ""
        for _ in range(3):
            _old = pb
            pb = _peel(pb, intent)
            pb = _peel(pb, WILLING_WORDS)   # 意愿词只在 before 侧剥
            pb = _peel(pb, noise)
            pb = _peel(pb, BEFORE_VERBS)    # 打开/点开/启动 —— 只剥 before 侧
            pb = _peel(pb, WEAK_EDGE_WORDS)
            if pb == _old:
                break
        # 剥完可能剩碎片（「帮我搜」→「帮」），清掉
        pb = _clean_residue(pb)

        # ② after 只做「单次边界剥」，绝不在内容里剥。
        #    否则「想要的未来」「我要我们在一起」会被剥成「未来」「我们在一起」。
        pa = after or ""
        for _ in range(3):          # 最多三轮，每轮只剥边界一层
            old = pa
            pa = _peel_once(pa, intent)            # 搜一下 / 想听
            pa = _peel_once(pa, noise)             # 帮我 / 看看
            pa = _peel_once(pa, WEAK_EDGE_WORDS)   # 上 / 在
            if pa == old:
                break

        # ③ 摘类型词（此时「视频周杰伦」已暴露到开头）
        cat = ""
        for src in ("after", "before"):
            s = pa if src == "after" else pb
            c, rest = _take_cat(s, types, tails)
            if c:
                cat = c
                if src == "after":
                    pa = rest
                else:
                    pb = rest
                break

        query = _extract_query(pb, pa, types, noise)
        if not query:
            return None, None, "缺少搜索关键词（比如「搜B站 周杰伦」）"

        # ④ 兜底：关键词里还剩类型词也摘掉
        c2, rest2 = _take_cat(query, types, tails)
        if c2 and rest2:
            cat = cat or c2
            query = _peel_once(rest2, noise).strip()

        if not query:
            return None, None, "缺少搜索关键词（比如「搜B站 周杰伦」）"

        tpl = types.get(cat) or types.get("") or ""
        if not tpl:
            return None, None, f"「{name}」没配置搜索地址"
        url = tpl.replace("{query}", quote(query))
        label = name + (f"·{cat}" if cat else "")
        return name, url, f"准API搜索（{label}，关键词「{query}」）"

    # 先判断有没有搜索意图
    has_intent = any(normalize(w) in raw for w in SEARCH_INTENT_WORDS)

    # ---- 形式 1：句子任意位置出现已知站点名 ----
    name, before, after = _find_site_anywhere(raw, site_idx)
    if name:
        # 「B站」裸写但没有搜索意图、也没有关键词 → 不算搜索（交给 Tier 1 打开首页）
        if not has_intent:
            # 同 build 的 before 侧剥法：把「打开/点开/帮我」之类剥掉再判断。
            # 否则「打开B站」会被当成搜「打开」，而不是打开 B 站首页。
            pb_p = before or ""
            for _ in range(3):
                _oldp = pb_p
                pb_p = _peel(pb_p, noise)
                pb_p = _peel(pb_p, BEFORE_VERBS)
                pb_p = _peel(pb_p, WILLING_WORDS)
                if pb_p == _oldp:
                    break
            probe = _extract_query(_clean_residue(pb_p), after, {}, noise)
            if not probe:
                return None, None, "不是搜索指令"   # 就是「B站」本身
        return build(name, before, after)

    # ---- 形式 2：有搜索意图但没有平台名 ----
    if has_intent:
        # 剥掉意图词和噪音，看还剩什么
        rest = raw
        for w in sorted(SEARCH_INTENT_WORDS + list(noise), key=len, reverse=True):
            nw = normalize(w)
            if nw:
                rest = rest.replace(nw, "")
        rest = rest.strip()
        if rest:
            return None, None, (
                f"要搜「{rest}」，但没说在哪儿搜。"
                "试试「搜B站 " + rest + "」")
        return None, None, "缺少搜索关键词"

    return None, None, "不是搜索指令"


# ================================================================ Tier 1.5：剧本

def match_playbook(text, books):
    raw = normalize(text)
    if not raw:
        return None, {}, "输入为空"

    best, best_score, best_params, best_trigger = None, -1, {}, None
    for name, book in books.items():
        for trig in book.get("triggers", []):
            slots = re.findall(r"\{(\w+)\}", trig)
            norm_trig = normalize(trig)

            if not slots:
                key = normalize(trig)
                if not key:
                    continue
                # 短触发词（<=2字）必须整句相等，避免"记事"命中"记事本"
                if len(key) <= 2:
                    hit = (raw == key) or (strip_prefix(raw) == key)
                else:
                    hit = key in raw
                if hit and len(key) > best_score:
                    best, best_score, best_params, best_trigger = name, len(key), {}, trig
                continue

            pattern = norm_trig
            for s in slots:
                pattern = pattern.replace("{" + s + "}", "(.+?)")
            try:
                m = re.search(pattern + "$", raw)
            except re.error:
                continue
            if m:
                params = dict(zip(slots, m.groups()))
                score = len(norm_trig) + 10
                if score > best_score:
                    best, best_score, best_params, best_trigger = name, score, params, trig

    if best:
        return best, best_params, f"命中「{best_trigger}」"
    return None, {}, "无匹配"


# ================================================================ Tier 2：本地 AI

_AI = {"ready": None, "model": None, "backend": None}


def ai_available():
    """检测本地 AI 是否可用"""
    if _AI["ready"] is not None:
        return _AI["ready"]

    # 1. 优先 Ollama
    try:
        import urllib.request
        urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=1)
        _AI["backend"] = "ollama"
        _AI["ready"] = True
        return True
    except Exception:
        pass

    # 2. 其次 llama-cpp-python
    try:
        import llama_cpp  # noqa
        _AI["backend"] = "llama_cpp"
        _AI["ready"] = True
        return True
    except ImportError:
        pass

    _AI["ready"] = False
    _AI["backend"] = None
    return False


def ai_classify(text, apps, books):
    """
    用本地 AI 把输入分类到某个 app 或剧本。
    返回 (类型, 名字) 或 (None, None)
    类型：'app' | 'playbook'
    """
    if not ai_available():
        return None, None

    options = []
    for a in apps:
        options.append(f"app:{a}")
    for b in books:
        options.append(f"playbook:{b}")

    prompt = (
        "你是意图分类器。把用户输入归类到下面某一个选项，只输出选项本身，不要解释。\n"
        "如果都不匹配，只输出 NONE。\n\n"
        "选项：\n" + "\n".join(options) + "\n\n"
        f"用户输入：{text}\n"
        "输出："
    )

    try:
        if _AI["backend"] == "ollama":
            import urllib.request
            import json as _j
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=_j.dumps({
                    "model": config.get_env().get("ollama_model", "qwen2.5:3b"),
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0}
                }).encode(),
                headers={"Content-Type": "application/json"}
            )
            resp = _j.loads(urllib.request.urlopen(req, timeout=30).read())
            answer = resp.get("response", "").strip()
        else:
            import llama_cpp
            if _AI["model"] is None:
                path = config.get_env().get("llama_model_path", "")
                if not path or not os.path.isfile(path):
                    return None, None
                _AI["model"] = llama_cpp.Llama(model_path=path, n_ctx=1024, verbose=False)
            out = _AI["model"](prompt, max_tokens=20, temperature=0)
            answer = out["choices"][0]["text"].strip()
    except Exception as e:
        emit.log("error", f"  [Tier 2] AI 调用失败：{e}")
        return None, None

    # 解析
    for opt in options:
        if opt in answer:
            kind, name = opt.split(":", 1)
            return kind, name
    return None, None


# ================================================================ Tier 1.7：索引

# ---------------------------------------------------------------- 索引（任意应用/文件夹）

INDEX_PATH = os.path.join(config.BASE_DIR, "index.json")
_INDEX = {"items": None, "ts": 0}


def load_index(force=False):
    if not force and _INDEX["items"] is not None:
        return _INDEX["items"]
    if not os.path.isfile(INDEX_PATH):
        _INDEX["items"] = []
        return []
    try:
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            items = json.load(f).get("items", [])
    except Exception:
        items = []
    _INDEX["items"] = items
    return items


def _clean_query(text):
    """清洗查询：去掉 快捷方式/.exe 等噪音"""
    s = text or ""
    for junk in (" - 快捷方式", "- 快捷方式", "快捷方式", " - Shortcut", "- Shortcut",
                 "Shortcut", ".exe", ".lnk", ".url"):
        s = s.replace(junk, "")
    return s.strip()


# ---- 文件索引入口：动作式前缀 + 中文数字归一化 + 缩写/分词 ----

# 文件类动词：说「打开文件 报告.docx」「找文件 报告」「搜索文件 报告」都能命中。
# 注意不能剥裸「文件」二字：「文件夹」会被剥成「夹」。
_FILE_VERBS = ("文件搜索", "搜索文件", "查找文件", "打开文件", "找文件")

# 句首前缀（文件动词 + 原有 PREFIXES），用于分词时去掉「打开」等噪音。
# 长的优先，避免「打开」先于「打开文件」被剥掉。
_TOKEN_PREFIXES = sorted(set(text.PREFIXES) | set(_FILE_VERBS),
                         key=len, reverse=True)
_LOOSE_PREFIX_RES = [
    (p, re.compile(r"\s*".join(re.escape(ch) for ch in p) + r"\s*", re.I))
    for p in _TOKEN_PREFIXES
]


def _index_body(raw):
    """把查询规整成用于比较的 body（保留旧 strip_prefix 行为 + 文件动词 + 数字归一化）。"""
    norm = normalize(raw)
    # 交替剥「文件动词」与「旧前缀」：支持「我要打开文件报告」这种组合
    for _ in range(4):
        old = norm
        for verb in _FILE_VERBS:
            if norm.startswith(verb) and len(norm) > len(verb):
                norm = norm[len(verb):]
                break
        norm = strip_prefix(norm)
        if norm == old:
            break
    return FI.normalize_cn_numbers(norm)


def _query_tokens(raw):
    """把查询切成词（分词匹配用）：去句首前缀 → 按空白/标点/中英边界切 → 去重。

    只保留长度 ≥2 的词，避免单字（的/了/我）造成误覆盖。
    「打开 年度 报告」→ ['年度', '报告']；「vsc」→ ['vsc']（单 token，走缩写匹配）。
    """
    s = str(raw or "")
    for _ in range(4):
        changed = False
        for _p, rx in _LOOSE_PREFIX_RES:
            m = rx.match(s)
            if m and m.end() > 0:
                s = s[m.end():]
                changed = True
                break
        if not changed:
            break
    out, seen = [], set()
    parts = re.split(r"[\s,，。、/\\|_\-+()（）\[\]【】{}<>《》\"'“”‘’:：;；!?！？.]+",
                     s.lower())
    for part in parts:
        for tok in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", part):
            tok = FI.normalize_cn_numbers(tok)
            if len(tok) >= 2 and tok not in seen:
                seen.add(tok)
                out.append(tok)
    return out


def _effective_index_mode(mode=None, minor=False):
    """本次匹配用哪一档文件模式：显式 minor / 显式 mode / 当前配置 mode。"""
    if minor:
        return "minor"
    if mode in FI.VALID_MODES:
        return mode
    return FI.current_mode()


def index_find(query, min_score=80, mode=None, minor=False):
    """
    在索引里找最匹配的应用/文件夹/文件。

    评分优先级：完全相等(100) > 前缀(94) > 包含(88) > 缩写/分词(84~87) > 模糊(≥0.6)
    同分时来源：recent > pinned > common > full（旧 app/folder 与 pinned 同级，
    靠 index.json 中旧条目在前压过同分文件条目；recent 可压过旧条目）。

    mode   "common" / "minor" / "full"，不传用 files_config 当前模式
    minor  True 等价于本次强制少数模式（F10 / 按住 F10 时路由传入）

    保持旧行为：现有 292 条 app/folder 在常用模式下仍按原公式得分；
    新增的 kind 过滤/中文数字/缩写/分词只在匹配层生效，不改 index.json。
    """
    eff_mode = _effective_index_mode(mode, minor)
    raw = _clean_query(query)
    body = _index_body(raw)
    if not body:
        return None, 0
    tokens = _query_tokens(raw)
    ascii_alnum = bool(re.fullmatch(r"[a-z0-9]+", body)) and len(body) >= 2

    best, best_s, best_rank = None, 0, -1
    for it in load_index():
        if not FI.entry_allowed(it, eff_mode):
            continue
        raw_name = it.get("name", "")
        name = FI.normalize_cn_numbers(normalize(raw_name))
        if not name:
            continue
        s = 0
        if body == name:
            s = 100
        elif name.startswith(body):
            s = 94
        elif body in name:
            s = 88
        elif name in body:
            # 关键：名字远短于查询时（如查询里含 "mc"），不能靠包含得分
            coverage = len(name) / max(len(body), 1)
            s = int(84 * coverage) if coverage >= 0.5 else 0
        else:
            d = edit_distance(body, name)
            ml = max(len(body), len(name))
            if ml and d <= max(1, ml // 6):
                r = 1.0 - d / ml
                # 任务书：模糊匹配相似度 ≥0.6 即可（旧代码是 0.7）
                if r >= 0.6:
                    s = int(r * 82)
        # 缩写匹配：vsc → Visual Studio Code（只补位，不抢完全/前缀/包含）
        if s < 86 and ascii_alnum:
            ini = FI.abbrev_initials(raw_name)
            if len(ini) >= 2 and (ini == body or ini.startswith(body)):
                s = 86
        # 分词匹配：多词查询按词覆盖率（完全覆盖 87，刚好低于「包含」88）
        if tokens and len(tokens) >= 2:
            hit_n = sum(1 for t in tokens if t in name)
            cov = hit_n / len(tokens)
            if cov >= 0.6:
                ts = min(87, int(84 + 3 * cov))
                if ts > s:
                    s = ts
        # 应用比文件夹略优先（同名时）——保留旧行为
        if s and it.get("kind") == "app":
            s = min(100, s + 1)
        if s < min_score:
            continue
        rank = FI.source_rank(it)
        if s > best_s or (s == best_s and rank > best_rank):
            best, best_s, best_rank = it, s, rank

    if best and best_s >= min_score:
        return best, best_s
    return None, 0
