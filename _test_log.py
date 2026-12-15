"""_test_log.py —— voicecore.log 的验收测试。

覆盖：
  1. 五个级别都能输出
  2. 控制台格式与 `print` **逐字一致**（StringIO 捕获，跟真 print 比对）
  3. 文件通道能落盘，行格式正确
  4. 多线程并发（10 线程 × 100 条 = 1000 条）不丢不乱
  5. log.tier() / log.audio() 格式正确
  6. print_to_log 迁移助手的基本行为

运行：python _test_log.py
"""

from __future__ import annotations

import io
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import contextlib

# 让测试能从项目根直接跑
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from voicecore.log import get_logger, setup_logging, shutdown_logging  # noqa: E402
import voicecore.log as vlog  # noqa: E402
import voicecore.print_to_log as ptl  # noqa: E402

PASSED = 0
FAILED = 0
FAILURES: list[str] = []


def check(cond, name, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        msg = f"{name}" + (f"  —— {detail}" if detail else "")
        FAILURES.append(msg)
        print(f"  [FAIL] {name}" + (f"  —— {detail}" if detail else ""))


def section(title):
    print()
    print("=" * 74)
    print(f" {title}")
    print("=" * 74)


class Capture:
    """把 setup_logging 的控制台通道接到一个 StringIO 上。"""

    def __init__(self):
        self.buf = io.StringIO()

    def __enter__(self):
        self.buf = io.StringIO()
        return self

    def __exit__(self, *a):
        return False

    @property
    def text(self):
        return self.buf.getvalue()


def fresh(tmp, level="DEBUG", console=True, stream=None):
    """重新装配日志到临时目录。"""
    shutdown_logging()
    return setup_logging(level=level, log_dir=tmp, console=console,
                         stream=stream, color=False)


def read_log(tmp) -> str:
    p = vlog.DailyFileHandler(log_dir=tmp)
    path = p._path_for(p._today())
    if not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


# =====================================================================
def test_levels(tmp):
    section("1. 五个级别都能输出")
    buf = io.StringIO()
    fresh(tmp, level="DEBUG", stream=buf)
    log = get_logger("test_levels")

    log.debug("调试信息 %d", 1)
    log.info("普通信息 %d", 2)
    log.warning("警告信息 %d", 3)
    log.error("错误信息 %d", 4)
    log.critical("严重信息 %d", 5)

    txt = buf.getvalue()
    for kw in ("调试信息 1", "普通信息 2", "警告信息 3", "错误信息 4", "严重信息 5"):
        check(kw in txt, f"控制台含「{kw}」", repr(txt))

    ftxt = read_log(tmp)
    for lv in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        check(f"[{lv}]" in ftxt, f"文件里有级别标记 [{lv}]")

    # 级别过滤：设成 WARNING 后 DEBUG/INFO 不出现
    buf2 = io.StringIO()
    fresh(tmp, level="WARNING", stream=buf2)
    log = get_logger("test_filter")
    log.debug("不该出现-debug")
    log.info("不该出现-info")
    log.warning("该出现-warning")
    t2 = buf2.getvalue()
    check("不该出现-debug" not in t2, "WARNING 级别下 DEBUG 被过滤")
    check("不该出现-info" not in t2, "WARNING 级别下 INFO 被过滤")
    check("该出现-warning" in t2, "WARNING 级别下 WARNING 照常输出")


# =====================================================================
def test_console_identical(tmp):
    section("2. 控制台输出与 print 逐字一致")
    buf = io.StringIO()
    fresh(tmp, level="DEBUG", stream=buf)
    log = get_logger("test_console")

    # --- 用例组：每项是 (python 源码表达式, 期望的 print 输出) ---
    cases = [
        ('f"  [Tier 1] {name}  ({how})"', {"name": "记事本", "how": "精确匹配「记事本」"}),
        ('f"  录音 {dur:.1f}s  峰值 {peak:.0f}"', {"dur": 1.2, "peak": 3200}),
        ('f"  [Tier 1.3] {s_name}  ({s_reason})"', {"s_name": "B站", "s_reason": "搜索：周杰伦"}),
        ('f"输入：{text}"', {"text": "打开b站"}),
        ('"=" * 70', {"name": None}),
        ('""', {}),
        ('"  缺少录音库：pip install sounddevice soundfile numpy"', {}),
        ('f"  [Tier 2] AI 调用失败：{e}"', {"e": "timeout"}),
        ('f"  {n:<8} [{lt}] {v}"', {"n": "记事本", "lt": "exe",
                                    "v": "C:\\\\Windows\\\\System32\\\\notepad.exe"}),
        ('f"  {ok_s} {nm:<22} {note}"', {"ok_s": "[OK]", "nm": "psutil", "note": "已安装"}),
    ]

    for src, env in cases:
        expr = eval(src, {}, dict(env))          # 期望值：直接 print 出来的样子
        expected = expr + "\n"
        # 记录：把同一个表达式走 log.info
        buf.truncate(0)
        buf.seek(0)
        log.info(eval(src, {}, dict(env)))
        actual = buf.getvalue()
        check(actual == expected,
              f"单行一致：{src[:44]}",
              f"expected={expected!r} actual={actual!r}")

    # 空行与分隔线的组合（模拟一段横幅）
    buf.truncate(0)
    buf.seek(0)
    pre = io.StringIO()
    with contextlib.redirect_stdout(pre):
        print()
        print("=" * 70)
        print("  语音模式")
        print("=" * 70)
    log.info("")
    log.info("=" * 70)
    log.info("  语音模式")
    log.info("=" * 70)
    check(buf.getvalue() == pre.getvalue(), "多行横幅整体一致",
          f"print={pre.getvalue()!r} log={buf.getvalue()!r}")

    # 非字符串参数：print 会 str() 它
    buf.truncate(0)
    buf.seek(0)
    pre = io.StringIO()
    with contextlib.redirect_stdout(pre):
        print(123)
        print([1, 2], "x")
    log.info(123)
    log.info([1, 2], "x")
    check(buf.getvalue() == pre.getvalue(), "非字符串参数（int/list）渲染一致",
          f"print={pre.getvalue()!r} log={buf.getvalue()!r}")

    # 延迟格式化：%s/%d 占位符
    buf.truncate(0)
    buf.seek(0)
    pre = io.StringIO()
    with contextlib.redirect_stdout(pre):
        print("已启动 %s" % "记事本")
    log.info("已启动 %s", "记事本")
    check(buf.getvalue() == pre.getvalue(), "延迟格式化 %s 一致",
          f"print={pre.getvalue()!r} log={buf.getvalue()!r}")

    # 百分号转义：消息里出现 % 时不能炸
    buf.truncate(0)
    buf.seek(0)
    log.info("进度 100%")
    check(buf.getvalue() == "进度 100%\n", "消息含裸 % 不报错", repr(buf.getvalue()))

    # 控制台不得出现时间戳/级别/模块名（这些只属于文件通道）
    buf.truncate(0)
    buf.seek(0)
    log.warning("纯消息")
    t = buf.getvalue()
    check(not re.search(r"\d{4}-\d{2}-\d{2}", t), "控制台无时间戳", repr(t))
    check("[WARNING]" not in t, "控制台无级别前缀", repr(t))
    check("test_console" not in t, "控制台无模块名", repr(t))


# =====================================================================
def test_file_channel(tmp):
    section("3. 文件通道落盘与行格式")
    bufs = io.StringIO()
    fresh(tmp, level="DEBUG", stream=bufs)
    log = get_logger("router")

    log.info("已启动 %s", "记事本")
    time.sleep(0.01)
    ftxt = read_log(tmp)
    check(bool(ftxt), "日志文件已创建", repr(ftxt))

    # 期望格式：2026-12-07 07:20:01 [INFO] router.py:123 [MainThread] xxxxx
    pat = (r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\] "
           r"[\w.\-/\\]+\.py:\d+ \[[\w\-\.]+\] 已启动 记事本$")
    line = ftxt.strip().splitlines()[-1] if ftxt.strip() else ""
    check(bool(re.match(pat, line)), "文件行格式符合约定", f"实际={line!r}")

    # 文件名格式
    names = os.listdir(tmp)
    check(any(re.fullmatch(r"voice_\d{8}\.log", n) for n in names),
          "文件名 voice_YYYYMMDD.log", str(names))

    # 中文字符不报错、不出现乱码替换符
    check("\ufffd" not in ftxt, "无编码损坏")

    # 文件里有完整信息但控制台没有
    c = bufs.getvalue()
    check("已启动 记事本" in c and "已启动 记事本" in ftxt,
          "两条通道都收到消息")
    check("[INFO]" not in c, "控制台不带级别，文件带级别")

    # 追加而不是覆盖：再写一条后，前面的还在
    n1 = len(ftxt.strip().splitlines())
    log.info("第二条")
    ftxt2 = read_log(tmp)
    check(len(ftxt2.strip().splitlines()) >= n1 + 1, "文件是追加写，不覆盖")

    # 跨天切文件（手动改 Handler 的日期）
    h = None
    for hh in vlog.logging.getLogger(vlog.ROOT_NAME).handlers:
        if isinstance(hh, vlog.DailyFileHandler):
            h = hh
    check(h is not None, "能找到文件 Handler")
    if h is not None:
        h._date = "19990101"
        h._stream and h._stream.close()
        h._stream = None
        log.info("切换后的一条")
        newp = h._path_for(h._today())
        check(os.path.isfile(newp), "跨天后重新打开当天文件", newp)


# =====================================================================
def test_threads(tmp):
    section("4. 多线程并发：10 线程 × 100 条 = 1000 条")
    buf = io.StringIO()
    fresh(tmp, level="DEBUG", stream=buf)
    log = get_logger("threads")

    N_THREADS = 10
    N_EACH = 100
    barrier = threading.Barrier(N_THREADS)
    errs = []

    def worker(tid):
        try:
            barrier.wait(timeout=10)
            for i in range(N_EACH):
                log.info("T%02d #%03d", tid, i)
        except Exception as e:                    # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=worker, args=(i,), name=f"w{i}") for i in range(N_THREADS)]
    t0 = time.time()
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    dt = time.time() - t0

    check(not errs, "线程无异常", str(errs))
    check(all(not t.is_alive() for t in ts), "所有线程结束")

    # ---- 控制台：1000 条，一条不多不少，整行不交错 ----
    cout = buf.getvalue()
    clines = [ln for ln in cout.splitlines() if ln.strip()]
    check(len(clines) == N_THREADS * N_EACH, f"控制台条数 = {N_THREADS*N_EACH}",
          f"实际 {len(clines)}")
    bad = [ln for ln in clines if not re.fullmatch(r"T\d{2} #\d{3}", ln)]
    check(not bad, "控制台每行都是完整的一行（无交错）", f"坏行 {bad[:3]}")

    # ---- 文件：同样 1000 条，且时间戳/级别前缀没被撕开 ----
    ftxt = read_log(tmp)
    flines = [ln for ln in ftxt.splitlines() if "T" in ln and "#" in ln]
    check(len(flines) == N_THREADS * N_EACH, f"文件条数 = {N_THREADS*N_EACH}",
          f"实际 {len(flines)}")
    badf = [ln for ln in flines
            if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\] .* T\d{2} #\d{3}$", ln)]
    check(not badf, "文件每行结构完整", f"坏行 {badf[:2]}")

    # ---- 不丢：每条 (tid, i) 出现且仅出现一次 ----
    keys_c = sorted(re.findall(r"(T\d{2} #\d{3})", cout))
    keys_f = sorted(re.findall(r"(T\d{2} #\d{3})", ftxt))
    expect = sorted(f"T{t:02d} #{i:03d}" for t in range(N_THREADS) for i in range(N_EACH))
    check(keys_c == expect, "控制台无丢失、无重复")
    check(keys_f == expect, "文件无丢失、无重复")

    # ---- 不乱：同一线程内部顺序单调递增 ----
    order_ok = True
    for t in range(N_THREADS):
        seq = [int(i) for tid, i in
               re.findall(r"T(\d{2}) #(\d{3})", ftxt) if int(tid) == t]
        if seq != sorted(seq):
            order_ok = False
            break
    check(order_ok, "同线程内顺序保持（不乱序）")

    # ---- 线程名进了文件 ----
    names_in_file = set(re.findall(r"\[(w\d+)\]", ftxt))
    check(len(names_in_file) >= 5, f"文件记录了线程名（{len(names_in_file)} 个不同线程）",
          str(sorted(names_in_file)))

    print(f"  ... 1000 条耗时 {dt:.3f}s")


# =====================================================================
def test_tier_audio(tmp):
    section("5. log.tier() / log.audio() 格式")
    buf = io.StringIO()
    fresh(tmp, level="DEBUG", stream=buf)
    log = get_logger("route")

    # ---- tier ----
    log.tier(1, "记事本", "精确匹配「记事本」")
    expect = "  [Tier 1] 记事本  (精确匹配「记事本」)\n"
    check(buf.getvalue() == expect, "tier(1) 与 route() 的 [Tier 1] 行一致",
          f"actual={buf.getvalue()!r}")

    buf.truncate(0)
    buf.seek(0)
    log.tier(1.5, "剧本 工作模式", "触发词匹配")
    check(buf.getvalue() == "  [Tier 1.5] 剧本 工作模式  (触发词匹配)\n",
          "小数级别 1.5 正确渲染", repr(buf.getvalue()))

    buf.truncate(0)
    buf.seek(0)
    log.tier(1.25, "能力 音量", "正则匹配")
    check("[Tier 1.25]" in buf.getvalue(), "1.25 正确渲染", repr(buf.getvalue()))

    buf.truncate(0)
    buf.seek(0)
    log.tier(1.3, "B站", "搜索：周杰伦")
    check("[Tier 1.3]" in buf.getvalue(), "1.3 正确渲染", repr(buf.getvalue()))

    # 失败命中 -> WARNING 级别（文件里能看出来）
    buf.truncate(0)
    buf.seek(0)
    log.tier(2, "未知", "AI 无法判断", ok=False)
    ftxt = read_log(tmp)
    check("AI 无法判断" in ftxt, "tier 失败也写进文件")
    check("[INFO]" in ftxt or "[WARNING]" in ftxt, "文件有级别标记")
    tier_lines = [ln for ln in ftxt.splitlines() if "[Tier 2]" in ln]
    check(any("[WARNING]" in ln for ln in tier_lines),
          "ok=False 的 tier 记为 WARNING",
          str(tier_lines[-2:]))

    # ---- audio ----
    buf.truncate(0)
    buf.seek(0)
    log.audio("录音", dur=1.2, peak=3200)
    check(buf.getvalue() == "  录音 1.2s  峰值 3200\n",
          "audio(录音) 与原有 print 逐字一致", f"actual={buf.getvalue()!r}")

    buf.truncate(0)
    buf.seek(0)
    log.audio("试设备", dur=0.5, peak=1573.6)
    check("1574" in buf.getvalue(), "peak 浮点四舍五入到整数", repr(buf.getvalue()))

    buf.truncate(0)
    buf.seek(0)
    log.audio("音量", value=60)
    check(buf.getvalue() == "  音量 音量 60\n",
          "已知字段渲染中文标签", f"actual={buf.getvalue()!r}")

    buf.truncate(0)
    buf.seek(0)
    log.audio("事件", foo=99)
    check(buf.getvalue() == "  事件 foo 99\n",
          "未知字段原样输出 key value", f"actual={buf.getvalue()!r}")

    ftxt = read_log(tmp)
    check("录音 1.2s  峰值 3200" in ftxt, "audio 事件写进文件")


# =====================================================================
def test_misc(tmp):
    section("6. 其他保证")
    buf = io.StringIO()
    fresh(tmp, level="INFO", stream=buf)

    # 幂等 setup
    setup_logging(level="INFO", log_dir=tmp, console=True, stream=buf, color=False)
    setup_logging(level="INFO", log_dir=tmp, console=True, stream=buf, color=False)
    root = vlog.logging.getLogger(vlog.ROOT_NAME)
    check(len(root.handlers) == 2, "重复 setup 不会叠加 Handler", str(root.handlers))
    check(root.propagate is False, "不向 root logger 传播（避免重复输出）")

    # 名字规整
    check(get_logger("launcher").name == "voice.launcher", "get_logger 自动加 voice. 前缀")
    check(get_logger("voice.launcher").name == "voice.launcher", "已有前缀不重复加")
    check(get_logger("__main__").name == "voice.main", "__main__ 规整为 main")
    check(get_logger().name == "voice", "空名返回根 logger")

    # 非法级别报错清晰
    try:
        vlog._to_level("VERBOSE")
        check(False, "非法级别应报错")
    except ValueError as e:
        check("未知日志级别" in str(e), "非法级别给出清晰错误")

    # 控制台关闭时只写文件
    b2 = io.StringIO()
    fresh(tmp, level="INFO", console=False, stream=b2)
    get_logger("x").info("只进文件")
    check(b2.getvalue() == "", "console=False 时控制台无输出")
    check("只进文件" in read_log(tmp), "console=False 时仍写文件")

    # 文件关闭时只写控制台
    b3 = io.StringIO()
    shutdown_logging()
    setup_logging(level="INFO", log_dir=tmp, console=True, file=False, stream=b3, color=False)
    get_logger("y").info("只上屏")
    check("只上屏" in b3.getvalue(), "file=False 时控制台正常")

    # 异常信息
    b4 = io.StringIO()
    shutdown_logging()
    setup_logging(level="INFO", log_dir=tmp, console=True, stream=b4, color=False)
    try:
        raise RuntimeError("炸了")
    except RuntimeError:
        get_logger("z").exception("处理失败")
    check("Traceback" in b4.getvalue(), "log.exception 输出堆栈")
    check("Traceback" in read_log(tmp), "堆栈也进文件")

    # 着色退出码/ANSI 不污染 StringIO
    check("\033[" not in b4.getvalue(), "非终端流不着色（无 ANSI 转义）")


# =====================================================================
def test_migration_helper(tmp):
    section("7. print_to_log 迁移助手")
    src = (
        'def f(x):\n'
        '    print("=" * 70)\n'
        '    print()\n'
        '    print("  语音模式")\n'
        '    print(f"  [Tier 1] {x}  (精确匹配)")\n'
        '    print("  录音 1.2s  峰值 3200")\n'
        '    print("> ", end="", flush=True)\n'
        '    print("  启动失败：%s" % x)\n'
        '    print("  多行"\n'
        '          "拼接")\n'
    )
    calls = ptl.scan_source(src, "demo.py")
    for c in calls:
        ptl.classify(c, src)
    check(len(calls) == 8, "扫描到 8 处 print", str(len(calls)))
    cats = [c.category for c in calls]
    check(cats.count(ptl.SKIP_DECOR) == 3, "3 处装饰/提示被判为跳过", str(cats))
    check(cats.count(ptl.MANUAL) == 1, "1 处多行被判为人工", str(cats))
    check(cats.count(ptl.AUTO_OK) >= 2, "至少 2 处可直接替换", str(cats))

    # 级别建议合理
    lv = {c.text: c.level for c in calls}
    f_line = [c for c in calls if "Tier 1" in c.text][0]
    check(f_line.level == "DEBUG", "[Tier 1] 判为 DEBUG", f_line.level)
    err_line = [c for c in calls if "失败" in c.text][0]
    check(err_line.level == "ERROR", "含「失败」判为 ERROR", err_line.level)

    # 建议代码长得对
    plain = [c for c in calls if c.literal == "  语音模式"][0]
    check(plain.suggestion.strip().startswith("log.info("), "建议调用 log.info",
          plain.suggestion)

    # 报告能生成且包含关键信息
    rep = ptl.Report()
    rep.files.append(("demo.py", len(calls)))
    rep.calls.extend(calls)
    txt = ptl.report_text(rep)
    check("print → log 迁移分析报告" in txt, "文本报告标题正确")
    md = ptl.report_markdown(rep)
    check(md.startswith("# print → log 迁移"), "markdown 报告可生成")
    js = ptl.report_json(rep)
    check('"total": 8' in js, "json 报告含总数", js[:80])

    # 对真实项目文件跑一遍（只读，不修改）
    for f in ("launcher.py", "lan_voice.py"):
        p = os.path.join(HERE, f)
        if os.path.isfile(p):
            r = ptl.report([p])
            check(r.total > 0, f"{f} 能扫出 print（{r.total} 处）")
            check(not r.errors, f"{f} 无扫描错误", str(r.errors))


# =====================================================================
def main():
    print("voicecore.log 验收测试")
    print(f"Python {sys.version.split()[0]}   cwd={os.getcwd()}")

    tmp = tempfile.mkdtemp(prefix="vlogtest_")
    try:
        for fn in (test_levels, test_console_identical, test_file_channel,
                   test_threads, test_tier_audio, test_misc, test_migration_helper):
            try:
                fn(tmp)
            except Exception:
                global FAILED
                FAILED += 1
                FAILURES.append(f"{fn.__name__} 抛出异常")
                print(f"  [FAIL] {fn.__name__} 抛出异常")
                traceback.print_exc()
    finally:
        shutdown_logging()
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    print("=" * 74)
    total = PASSED + FAILED
    print(f" 结果：{PASSED} 通过 / {FAILED} 失败 / 共 {total} 项")
    if FAILURES:
        print(" 失败明细：")
        for f in FAILURES:
            print(f"   - {f}")
    else:
        print(" 全部通过 ✅")
    print("=" * 74)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
