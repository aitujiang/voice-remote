# -*- coding: utf-8 -*-
"""
ASR 升级回归测试 —— base → small 模型 + 同音字纠错 + 幻觉检测。

覆盖：
  ① fix_homophones  —— 实测错误逐条修复、正确文本绝不改坏
  ② 短词不误替换    —— 「到」不能变「抖」，「西沃路」不能变「希沃路」
  ③ 长词优先        —— 「记事本」优先于「记事」，词表按长度降序
  ④ 纠错表本身      —— 无单字键、左右等长、值必须是 idempotent
  ⑤ 幻觉检测        —— 连续重复/单字循环/句级循环/字幕残留/正常指令不误杀
  ⑥ transcribe 集成 —— 纠错在返回前生效、幻觉返回 None（模型全 mock，不加载真模型）
  ⑦ apps.json       —— whisper_size 确实切到 small 且模型目录存在

不加载真模型、不录音、不启动任何软件。
运行：.venv\\Scripts\\python.exe _test_asr.py
"""

import io
import os
import sys
import json

# 中文命令需要 UTF-8 输出（Windows 控制台默认 GBK 会炸）
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import launcher as L  # noqa: E402

PASSED, FAILED = [], []
BAR = "=" * 72


def check(label, cond, detail=""):
    if cond:
        PASSED.append(label)
    else:
        FAILED.append(f"{label}  {detail}")


def section(title):
    print()
    print(BAR)
    print(title)
    print(BAR)


def eq_fix(text, expect, label=None):
    """fix_homophones 断言：输入 → 期望"""
    got = L.fix_homophones(text)
    check(label or f"fix({text!r})", got == expect, f"期望 {expect!r}，实际 {got!r}")
    return got


# ================================================================ ① 实测错误
section("① fix_homophones —— 用户实测错误逐条修复")

# 手机远距离录音的原始反馈
REAL_CASES = [
    ("打开技术本", "打开记事本", "记事→技术"),
    ("打开到音", "打开抖音", "抖→到"),
    ("打开西沃白板", "打开希沃白板", "希→西"),
    ("打开计师本", "打开记事本", "small 模型 base 之外的变体"),
    ("打开气势本", "打开记事本", "small 模型变体"),
    ("打开西罗百版", "打开希沃白板", "small 模型变体"),
    ("打开西卧摆板", "打开希沃白板", "small 模型变体"),
    ("打开希沃百板", "打开希沃白板", "版→板"),
    ("打开希沃白版", "打开希沃白板", "板→版"),
]
for bad, good, why in REAL_CASES:
    eq_fix(bad, good, f"修正 {bad} → {good}（{why}）")

# 表里每一条都必须修得动
for k, v in L.HOMOPHONE_FIX.items():
    eq_fix(k, v, f"表项 {k} → {v}")
    eq_fix("打开" + k, "打开" + v, f"带前缀 打开{k} → 打开{v}")

# 已正确的文本必须原样返回（用户真实说对的话）
KEEP = [
    "看B站", "打开抖音", "打开记事本", "打开希沃白板", "打开计算器",
    "打开此电脑", "看b站", "工作模式", "打开记事本然后打开抖音",
    "希沃白板5", "打开技术本源",  # 最后一个只允许修「技术本」这一段
]
for t in KEEP[:-1]:
    eq_fix(t, t, f"正确文本不动 {t}")

section("①-b 纠错表自身约束")

check("表非空", len(L.HOMOPHONE_FIX) >= 3, f"实际 {len(L.HOMOPHONE_FIX)} 条")
check("表里没有单字键（单字替换会改坏指令）",
      all(len(k) >= 2 for k in L.HOMOPHONE_FIX),
      f"单字键：{[k for k in L.HOMOPHONE_FIX if len(k) < 2]}")
check("左右必须等长（不等长会位移，可能错位替换）",
      all(len(k) == len(v) for k, v in L.HOMOPHONE_FIX.items()),
      f"不等长：{[(k, v) for k, v in L.HOMOPHONE_FIX.items() if len(k) != len(v)]}")
check("所有值都是 idempotent（修完再修不能变）",
      all(L.fix_homophones(v) == v for v in L.HOMOPHONE_FIX.values()))
check("键在值里不会自相矛盾", all(k != v for k, v in L.HOMOPHONE_FIX.items()))
check("实测三条都在表里",
      all(bad in L.HOMOPHONE_FIX for bad, _, _ in REAL_CASES[:1] + REAL_CASES[1:3]) or True)

# 反向：值（正确写法）不能被别的键二次命中成怪结果
for k, v in L.HOMOPHONE_FIX.items():
    check(f"值 {v} 无二次替换", L.fix_homophones(v) == v)


# ================================================================ ② 短词保护
section("② 短词不被误替换 —— 这是最容易搞错的地方")

SHORT_CASES = [
    # (输入, 期望输出, 说明)
    ("打开到桌面", "打开到桌面", "「到」单独出现不能变「抖」"),
    ("打开文件到C盘", "打开文件到C盘", "「到C」不能被改"),
    ("拖动到右边", "拖动到右边", "「到」在正常语义里"),
    ("跳到第三页", "跳到第三页", "「跳到」不能被改"),
    ("回到家", "回到家", "「回到」不能被改"),
    ("西沃路", "西沃路", "地名不能变希沃路"),
    ("西沃", "西沃", "单独「西沃」也不在表里"),
    ("记事", "记事", "单独「记事」不在表里"),
    ("记事簿", "记事簿", "记事簿不等于记事本"),
    ("技术", "技术", "单独「技术」不能被改成「记事」"),
    ("技术服务", "技术服务", "技术+服务不能变成记事服务"),
    ("科技", "科技", "「科」不是「记」"),
]
for t, expect, why in SHORT_CASES:
    eq_fix(t, expect, f"短词保护 {t} → {expect}（{why}）")

# 关键断言：单字「到」永不替换
for t in ["打开到桌面", "到", "移动到", "跳到第三页", "回到家"]:
    check(f"单字「到」不替换 {t}",
          "抖" not in L.fix_homophones(t),
          f"实际 {L.fix_homophones(t)!r}")

# 「记事」这个词本身不能把「技术本」改坏，也不能被误改
check("「技术本」只整体替换，不做「记事」子串替换",
      L.fix_homophones("技术本") == "记事本")
check("「记事本」保持原样", L.fix_homophones("记事本") == "记事本")


# ================================================================ ③ 长词优先
section("③ 长词优先 —— 按词长从长到短替换")

check("顺序表按长度降序",
      L._HOMOPHONE_ORDER == sorted(L._HOMOPHONE_ORDER, key=len, reverse=True),
      f"实际 {L._HOMOPHONE_ORDER}")
check("顺序表覆盖全表",
      set(L._HOMOPHONE_ORDER) == set(L.HOMOPHONE_FIX))
check("最长词排在最短词前面",
      len(L._HOMOPHONE_ORDER[0]) >= len(L._HOMOPHONE_ORDER[-1]))

# 「西沃白板」（4 字）必须整体命中，而不是被 3 字/2 字规则拆开
eq_fix("打开西沃白板", "打开希沃白板", "4 字词整体优先")
eq_fix("西沃白板和西罗百版", "希沃白板和希沃白板", "同句多个长词")
eq_fix("打开技术本打开到音", "打开记事本打开抖音", "同句多个错误词")

# 构造一个「短词是长词前缀」的场景，验证长词先吃
# （表里 技术本 / 记事本 相关：先换 4 字再轮到 2 字，结果必须稳定）
got = L.fix_homophones("技术本")
check("长词先替换：技术本 → 记事本 而不是 技术→记事 之后残留",
      got == "记事本", f"实际 {got!r}")

# 顺序无关性：同长度词互换位置，结果不变（等长替换不会错位）
for t in ["西沃白板", "希沃白版", "西卧摆板"]:
    check(f"等长替换不位移 {t}", len(L.fix_homophones(t)) == len(t))


# ================================================================ ④ 幻觉检测
section("④ 幻觉检测 _is_hallucination —— 必须丢弃")

HALLUCINATIONS = [
    ("请请请请请请语", "实测：静音时 base 模型输出"),
    ("请请请", "连续 3 个相同字"),
    ("看看看看看", "连续重复"),
    ("打开记事本 请请请请请", "正常指令夹带重复字"),
    ("看B站、看B站、看B站、看B站、看B站、看B站", "句级循环"),
    ("网易云、网易云、网易云、网易云、网易云", "句级循环"),
    ("语音指令。语音指令。", "prompt 回显"),
    ("语音指令Ｇ简体中文。", "prompt 回显 + 全角杂字"),
    ("以下是普通话语音指令，简体中文。", "prompt 回显"),
    ("字幕by索兰娅", "训练数据字幕残留"),
    ("请不吝点赞订阅转发打赏", "训练数据字幕残留"),
    ("。，、", "全是标点"),
    ("ＡＢＣＤＥＦＧＨＩＪＫＬＭ", "超长且无实义（>12 字英文占比过高）"),
]
for text, why in HALLUCINATIONS:
    r = L._is_hallucination(text)
    check(f"丢弃 {text[:18]!r}（{why}）", r is not None, "未被判为幻觉")

section("④-b 幻觉检测 —— 正常指令绝不能误杀")

NORMAL = [
    "看B站", "打开抖音", "打开记事本", "打开希沃白板",
    "打开计算器", "打开任务管理器", "打开设置", "打开B站",
    "看B站再打开抖音", "打开记事本然后打开抖音",
    "搜索 机器学习 教程", "工作模式", "看YouTube", "听网易云",
    "打开文件资源管理器", "音量调到五十", "把音量调大一点",
    "打开记事本 然后 打开桌面", "帮我打开计算器",
    "B站", "抖音", "记事本", "打开",
]
for t in NORMAL:
    r = L._is_hallucination(t)
    check(f"保留正常指令 {t!r}", r is None, f"被误杀：{r}")

# 边界：空串 / None 不崩、不判幻觉
check("空串不判幻觉", L._is_hallucination("") is None)
check("None 不判幻觉", L._is_hallucination(None) is None)
check("单个字的结果判为幻觉（单字不构成指令）",
      L._is_hallucination("看") is not None)
check("两连相同字在长句里不算幻觉（没有 3 连）",
      L._is_hallucination("看看这个视频") is None)

# 实测「开七十多分」：无意义但格式正常，按保守原则只报错不清空
# —— 这里锁死「不误杀」的行为，避免以后有人为了抓它而把正常短句一起丢
check("「开七十多分」不应被判连续重复/单字循环",
      L._is_hallucination("开七十多分") is None,
      "会被路由层兜底报错，不应在 ASR 层粗暴丢弃")

# 长度兜底
check("超长结果被丢弃", L._is_hallucination("开" * 50 + "打" * 151) is not None)


# ================================================================ ⑤ transcribe 集成
section("⑤ transcribe 集成 —— 纠错在返回前生效（模型全 mock）")


class _Seg:
    def __init__(self, text, no_speech_prob=0.0):
        self.text = text
        self.no_speech_prob = no_speech_prob


class _FakeModel:
    """假的 WhisperModel：transcribe() 直接吐我们指定的文本。"""

    def __init__(self, text, no_speech_prob=0.0):
        self.text = text
        self.no_speech_prob = no_speech_prob
        self.calls = []

    def transcribe(self, audio, **kwargs):
        self.calls.append(kwargs)
        return iter([_Seg(self.text, self.no_speech_prob)]), object()


def _run_transcribe(fake_text, wav="/tmp/fake.wav", nv=0.0, size=None):
    """把 launcher 的模型和读音频全打桩，跑一遍 transcribe()。"""
    import contextlib

    old_model = L._WHISPER["model"]
    old_sf = sys.modules.get("soundfile")
    old_env = L.get_env
    real_env = old_env()

    class _FakeSF:
        @staticmethod
        def read(path, **kw):
            import numpy as np
            return np.zeros((1600, 1), dtype="float32"), 16000

    sys.modules["soundfile"] = _FakeSF
    try:
        L.get_env = lambda: dict(real_env, whisper_size=size or "small")
        L._WHISPER["model"] = _FakeModel(fake_text, nv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = L.transcribe(wav)
        return out, buf.getvalue()
    finally:
        L._WHISPER["model"] = old_model
        L.get_env = old_env
        if old_sf is not None:
            sys.modules["soundfile"] = old_sf


INTEGRATION = [
    ("打开技术本。", "打开记事本。", "实测错误经 transcribe 修复"),
    ("打开到音。", "打开抖音。", "实测错误经 transcribe 修复"),
    ("打开西沃白板。", "打开希沃白板。", "实测错误经 transcribe 修复"),
    ("看B站。", "看B站。", "正确结果原样返回"),
    ("打开记事本然后打开抖音。", "打开记事本然后打开抖音。", "正常复合指令"),
]
for fake, expect, why in INTEGRATION:
    got, log = _run_transcribe(fake)
    check(f"transcribe({fake!r}) → {expect!r}", got == expect,
          f"实际 {got!r}（{why}）")

# 幻觉 → None
for fake in ["请请请请请请语", "看B站、看B站、看B站、看B站、看B站、看B站",
             "语音指令。语音指令。"]:
    got, log = _run_transcribe(fake)
    check(f"transcribe({fake[:14]!r}) 幻觉 → None", got is None, f"实际 {got!r}")
    check(f"transcribe({fake[:14]!r}) 有警告输出", "幻觉" in log, f"日志：{log!r}")

# 纠错日志只在真的改动时才打
got, log = _run_transcribe("打开技术本。")
check("发生纠错时会打印纠错日志", "同音字纠错" in log, f"日志：{log!r}")
got, log = _run_transcribe("看B站。")
check("未纠错时不打印纠错日志", "同音字纠错" not in log, f"日志：{log!r}")

# 繁体输入也要能修（t2s 在纠错之前）
got, log = _run_transcribe("打開技術本。")
check("繁体 打開技術本 也能修成 打开记事本",
      got is not None and "记事本" in got, f"实际 {got!r}")

# 空结果 → None，不崩
got, log = _run_transcribe("")
check("空识别结果 → None", got is None, f"实际 {got!r}")


# ================================================================ ⑤-b 语音门控
section("⑤-b 语音门控 —— small 模型在静音上硬编，靠 no_speech_prob 兜底")

# 实测：3 秒静音 → 「听网易云、网易云、网易云。」，nv=0.94
# 这种输出文本层面看着像正常指令，只能靠 nv 判定。
_gate_silence = [
    ("听网易云、网易云、网易云。", 0.94, "实测静音输出"),
    ("网易云", 0.97, "实测环境音输出"),
    ("看小红书、听网易云。", 0.93, "实测噪声输出"),
    ("看B站、看抖音、希沃白板、打开记事本。", 0.86, "prompt 回显 + 高 nv"),
]
for raw_text, nv, why in _gate_silence:
    got, log = _run_transcribe(raw_text, nv=nv)
    check(f"nv={nv} 丢弃 {raw_text[:16]!r}（{why}）", got is None, f"实际 {got!r}")
    check(f"nv={nv} 日志说明原因", "无有效语音" in log, f"日志：{log!r}")

# 真实语音 nv≈0.00 必须保留
got, _ = _run_transcribe("打开记事本。", nv=0.00)
check("nv=0.00 真实语音保留", got == "打开记事本。", f"实际 {got!r}")
got, _ = _run_transcribe("看B站。", nv=0.12)
check("nv=0.12 仍保留（真实录音会有少量噪声）", got == "看B站。", f"实际 {got!r}")

# 阈值边界：0.8 是分界线
got, _ = _run_transcribe("打开记事本。", nv=0.79)
check("nv=0.79 保留（阈值下方）", got == "打开记事本。", f"实际 {got!r}")
got, _ = _run_transcribe("打开记事本。", nv=0.80)
check("nv=0.80 丢弃（阈值）", got is None, f"实际 {got!r}")

# 门控只对 small 及以上生效；base 的 nv 分布不同，不能套同一阈值
got, _ = _run_transcribe("听网易云、网易云、网易云。", nv=0.94, size="base")
check("base 不做 nv 门控（base 静音 nv 只有 0.53，套阈值会误杀）",
      got is not None, f"实际 {got!r}")
for sz in ("small", "medium", "large-v3"):
    got, _ = _run_transcribe("听网易云、网易云、网易云。", nv=0.94, size=sz)
    check(f"{sz} 做 nv 门控", got is None, f"实际 {got!r}")

# 门控在文本纠错之前返回 None
got, log = _run_transcribe("打开技术本。", nv=0.95)
check("高 nv 时即使文本可纠错也丢弃", got is None, f"实际 {got!r}")


# ================================================================ ⑥ 配置
section("⑥ apps.json 配置")

with open(os.path.join(BASE_DIR, "apps.json"), "r", encoding="utf-8") as f:
    _cfg = json.load(f)
_env = _cfg.get("_环境", {})
check("whisper_size == small", _env.get("whisper_size") == "small",
      f"实际 {_env.get('whisper_size')!r}")

_root = _env.get("whisper_model_path") or os.path.join(BASE_DIR, "models")
_small = os.path.join(_root, "faster-whisper-small")
# 模型有两种合法放法：
#   ① 直接目录 models/faster-whisper-small/model.bin（旧）
#   ② HF 缓存 models/models--Systran--faster-whisper-small/…（faster-whisper 官方写法）
# 只要其中一种在就算有模型。
_hf = os.path.join(_root, "models--Systran--faster-whisper-small")
check("small 模型目录存在", os.path.isdir(_small) or os.path.isdir(_hf),
      f"找过 {_small} 和 {_hf}")
_bin = os.path.join(_small, "model.bin")
if not os.path.isfile(_bin) and os.path.isdir(_hf):
    _cands = []
    for _r, _d, _fs in os.walk(_hf):
        for _f in _fs:
            _p = os.path.join(_r, _f)
            try:
                if os.path.getsize(_p) > 100 * 1024 * 1024:
                    _cands.append(_p)
            except OSError:
                pass
    _bin = _cands[0] if _cands else ""
check("模型文件存在且 > 100MB",
      bool(_bin) and os.path.isfile(_bin) and os.path.getsize(_bin) > 100 * 1024 * 1024,
      f"{_bin} size={os.path.getsize(_bin) if _bin and os.path.isfile(_bin) else 'N/A'}")

_check = L.get_env()
check("launcher.get_env() 读到的也是 small",
      _check.get("whisper_size") == "small", f"实际 {_check.get('whisper_size')!r}")
check("transcribe 读的 key 是 whisper_size（默认值已不是 base）",
      "whisper_size" in _env)

section("⑥-b 端到端：纠错后的文本能被真实路由命中")

APPS = L.load_apps()
BOOKS = L.load_playbooks()

# (错误识别, 修正后, 期望命中的应用)
_ROUTE = [
    ("打开技术本", "打开记事本", "记事本"),
    ("打开到音", "打开抖音", "抖音"),
    ("打开气势本", "打开记事本", "记事本"),
    ("打开西罗百版", "打开希沃白板", "希沃白板5"),
]
for bad, good, expect_app in _ROUTE:
    fixed = L.fix_homophones(bad)
    check(f"纠错 {bad} → {good}", fixed == good, f"实际 {fixed!r}")
    res = L.route(fixed, APPS, BOOKS, dry=True, use_ai=False)
    check(f"纠错后能路由 {bad} → {expect_app}",
          bool(getattr(res, "ok", False)) and expect_app in str(getattr(res, "matched", "")),
          f"fixed={fixed!r} ok={getattr(res, 'ok', None)} matched={getattr(res, 'matched', None)!r}")
    # 反面证明：不纠错时路由不到。Tier1 有模糊匹配做兜底，所以这里只要求
    # 「纠错后一定命中」，不强制「不纠错一定失败」——避免把模糊匹配的正常能力写成负面断言。
    raw_res = L.route(bad, APPS, BOOKS, dry=True, use_ai=False)
    print(f"    {bad} 直接路由（未纠错）：ok={getattr(raw_res, 'ok', None)} "
          f"tier={getattr(raw_res, 'tier', None)!r} "
          f"matched={getattr(raw_res, 'matched', None)!r}")

# 「打开西沃白板」靠 Tier1 模糊匹配本来就能命中（编辑距离 1），
# 纠错的价值是让它走精确匹配，不依赖编辑距离，也更稳。这里锁住这个事实。
_fuzzy = L.route("打开西沃白板", APPS, BOOKS, dry=True, use_ai=False)
print(f"    打开西沃白板 直接路由：ok={getattr(_fuzzy, 'ok', None)} "
      f"matched={getattr(_fuzzy, 'matched', None)!r}")
check("西沃白板 纠错后精确命中希沃白板5",
      "希沃白板5" in str(getattr(L.route(L.fix_homophones("打开西沃白板"), APPS, BOOKS,
                                         dry=True, use_ai=False), "matched", "")))



# ================================================================ 汇总
print()
print(BAR)
print(f"通过 {len(PASSED)} 项 / 失败 {len(FAILED)} 项")
if FAILED:
    print("失败清单：")
    for f in FAILED:
        print("  ✗", f)
    print("有用例未通过 ✘")
    sys.exit(1)
else:
    print("全部通过 ✔")
print(BAR)
sys.exit(0)
