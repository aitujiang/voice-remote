#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""统一回归测试入口 —— 汇总跑完根目录下所有 _test_*.py。

设计要点
--------
1. **纯发现**：glob 出 ``_test_*.py``，不写死名单。新加一套测试自动被收进来。
2. **子进程隔离**：每个测试脚本单独起一个 Python 进程。原因不是洁癖——
   ``_test_*.py`` 会在模块顶层 ``import launcher``、修改全局 ``CAPS``、
   改环境变量，同进程跑必然互相污染；子进程还顺带解决「一套崩了带走全部」。
3. **宽松解析**：脚本约定输出 ``通过 N 项 / 失败 M 项``，但这里不只认这一种
   写法（见 ``parse_result``）。抓不到就标 UNKNOWN——**UNKNOWN 不算失败**，
   因为「格式变了」和「测试挂了」是两件事，不能混为一谈。
4. **退出码以脚本为准，数字为辅**：脚本自己 `sys.exit(0/1)` 是它对自己结果
   的最终判定，比我们猜正则更可信。两者冲突时以非零退出码为准（失败）。

用法
----
    python run_all_tests.py              # 全部
    python run_all_tests.py --fast       # 只跑耗时最短的几套
    python run_all_tests.py --only route # 只跑名字含 route 的
    python run_all_tests.py --verbose    # 打印每套的完整输出
    python run_all_tests.py --bail       # 第一个失败就停

退出码：全过 0，有失败 1。

**本文件只读测试脚本、不修改任何东西。**
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PATTERN = "_test_*.py"


def _force_utf8_stdio() -> None:
    """把本进程的 stdout/stderr 切成 UTF-8，并关掉 UnicodeEncodeError。

    不这么做的后果实测过：控制台是 GBK 时，打印 ``✅`` 会直接
    ``UnicodeEncodeError: 'gbk' codec can't encode character '\\u2705'``，
    本文件自己就先崩了，根本轮不到报测试结果。

    这里做三层保险：
      ① reconfigure(encoding='utf-8')（Python 3.7+）
      ② errors='replace' 兜底，任何意外字符都退化成 '?' 而不是抛异常
      ③ 连 reconfigure 都失败（被重定向到奇怪对象）就整体替换成 bool 安全的包装
    """
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                              # noqa: BLE001
            try:
                import io
                setattr(sys, stream_name, io.TextIOWrapper(
                    stream.buffer, encoding="utf-8", errors="replace",
                    line_buffering=True))
            except Exception:                          # noqa: BLE001
                pass


_force_utf8_stdio()

# 子进程默认超时。ASR 那套会加载模型，给足余量。
DEFAULT_TIMEOUT = 300

# 失败时回显的尾部行数
TAIL_LINES = 30


# ============================================================================
# 一、输出解析
# ============================================================================
#
# 现有脚本的格式（已实测 6 套完全一致）：
#     通过 129 项 / 失败 0 项
#
# 但这里刻意用宽松正则，兼容将来可能出现的变体：
#     通过 129 项 / 失败 0 项
#     通过 129 / 失败 0
#     通过：129 项，失败：0 项
#     通过 129 项, 失败 0 项
#
# 也认 pytest / unittest 风格的汇总行。

# 中文格式：捕获「通过」和「失败」两组数字
#   「通过 129 项 / 失败 0 项」
#   「结果：84 通过 / 3 失败 / 共 87 项」   ← 数字在前的变体（_test_log.py 就是这种）
_CN_RE = re.compile(
    r"通过\s*[:：]?\s*(\d+)\s*项?\s*[/,，]\s*失败\s*[:：]?\s*(\d+)",
)
# 数字在前：「84 通过 / 3 失败」；必须要求前后不粘连别的数字，避免误抓行内统计
_CN_REV_RE = re.compile(
    r"(\d+)\s*项?\s*通过\s*[/,，]\s*(\d+)\s*项?\s*失败",
)

# 英文变体：passed=12 failed=0 / Passed: 12, Failed: 0 / 12 passed, 0 failed
_EN_RE = [
    re.compile(r"(\d+)\s+passed[,，\s]+(\d+)\s+failed", re.I),
    re.compile(r"passed\s*[:=]\s*(\d+).*?failed\s*[:=]\s*(\d+)", re.I),
]

# pytest 的 "=== 1 failed, 12 passed in 0.5s ==="
_PYTEST_FAIL_RE = re.compile(r"=\s*.*?(\d+)\s+failed.*?(\d+)\s+passed.*?=", re.I)
_PYTEST_OK_RE = re.compile(r"=\s*.*?(\d+)\s+passed.*?=", re.I)


def parse_result(output: str):
    """从子进程输出里解析 (passed, failed)。

    返回 (passed, failed)；抓不到任何汇总行时返回 (None, None) → UNKNOWN。
    先找最后一次出现的汇总行（脚本可能在过程中打印过中间统计）。
    """
    # 1. 中文格式（本项目主格式）
    hits = _CN_RE.findall(output)
    if hits:
        passed, failed = hits[-1]
        return int(passed), int(failed)

    # 1b. 中文数字在前变体：「结果：84 通过 / 3 失败」
    hits = _CN_REV_RE.findall(output)
    if hits:
        passed, failed = hits[-1]
        return int(passed), int(failed)

    # 2. 英文 "N passed, M failed"
    for rx in _EN_RE:
        hits = rx.findall(output)
        if hits:
            passed, failed = hits[-1]
            return int(passed), int(failed)

    # 3. pytest 失败优先（failed 分支要把顺序对调回来）
    hits = _PYTEST_FAIL_RE.findall(output)
    if hits:
        failed, passed = hits[-1]
        return int(passed), int(failed)

    # 4. pytest 全过："=== 12 passed in 0.5s ==="
    hits = _PYTEST_OK_RE.findall(output)
    if hits:
        return int(hits[-1]), 0

    # 5. 兜底：只认「失败 N 项」这一半（有些脚本不报通过数）
    m = re.search(r"失败\s*[:：]?\s*(\d+)\s*项", output)
    if m:
        return None, int(m.group(1))

    return None, None


# ============================================================================
# 二、发现测试
# ============================================================================


def discover() -> list[Path]:
    """找出根目录下所有 _test_*.py，按文件名排序保证输出稳定。"""
    return sorted(p for p in BASE_DIR.glob(PATTERN) if p.is_file())


def match_name(path: Path, only: str) -> bool:
    """--only 的匹配：不区分大小写，**子串匹配**，可省略 _test_ 前缀和 .py。

    这样 ``--only route`` / ``--only _test_route`` / ``--only ROUTE.py`` 都能命中。
    """
    if not only:
        return True
    needle = only.strip().lower()
    if needle.endswith(".py"):
        needle = needle[:-3]
    if needle.startswith("_test_"):
        needle = needle[len("_test_"):]
    return needle in path.stem.lower()


# ============================================================================
# 三、执行单套测试
# ============================================================================


class Result:
    """一次子进程执行的完整结果。"""

    __slots__ = ("path", "passed", "failed", "elapsed", "exit_code",
                 "output", "timed_out", "error")

    def __init__(self, path: Path):
        self.path = path
        self.passed = None
        self.failed = None
        self.elapsed = 0.0
        self.exit_code = None
        self.output = ""
        self.timed_out = False
        self.error = ""

    # ---- 判定 ----

    @property
    def status(self) -> str:
        """OK / FAIL / UNKNOWN / ERROR / TIMEOUT"""
        if self.timed_out:
            return "TIMEOUT"
        if self.exit_code is None:
            return "ERROR"
        # 退出码非零 = 脚本自己判定失败，优先级最高
        if self.exit_code != 0:
            return "FAIL"
        # 退出码 0 但明确报了失败数 > 0：脚本可能忘了 sys.exit(1)，照样算失败
        if self.failed and self.failed > 0:
            return "FAIL"
        # 退出码 0、没报失败数、也没通过数 → 拿不到结论，但不算失败
        if self.passed is None and self.failed is None:
            return "UNKNOWN"
        return "OK"

    @property
    def is_failure(self) -> bool:
        return self.status in ("FAIL", "TIMEOUT", "ERROR")

    @property
    def counts(self) -> str:
        """「129/129」这种展示串。"""
        if self.passed is None and self.failed is None:
            return "—"
        p = "-" if self.passed is None else self.passed
        f = "-" if self.failed is None else self.failed
        return f"{p}/{f}"

    @property
    def total(self) -> int:
        return (self.passed or 0) + (self.failed or 0)


def run_one(path: Path, timeout: int, verbose: bool) -> Result:
    """在独立子进程里跑一套测试。"""
    r = Result(path)

    env = dict(os.environ)
    # 关键：子进程强制 UTF-8。项目里有 ✔ / ─ 这类字符，
    # 在 GBK 控制台下 print 会直接 UnicodeEncodeError 崩掉。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 避免子进程往当前目录写 .pyc 造成噪音（不影响行为，只是干净）
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    cmd = [sys.executable, str(path.name)]
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(BASE_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,   # 合并，免得失败详情和 traceback 分家
            timeout=timeout,
        )
        r.exit_code = proc.returncode
        raw = proc.stdout or b""
        # 统一按 utf-8 解；坏字节直接替换，绝不让解码失败把整轮跑挂掉
        r.output = raw.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired as e:
        r.timed_out = True
        r.exit_code = None
        raw = e.stdout or b""
        if isinstance(raw, str):
            r.output = raw
        else:
            r.output = raw.decode("utf-8", errors="replace")
        r.output += f"\n[超时] 超过 {timeout}s 被终止\n"
    except Exception as e:                              # noqa: BLE001
        r.exit_code = None
        r.error = f"{type(e).__name__}: {e}"
        r.output = r.error
    finally:
        r.elapsed = time.perf_counter() - started

    r.passed, r.failed = parse_result(r.output)

    if verbose:
        print(r.output, end="" if r.output.endswith("\n") else "\n")
    return r


# ============================================================================
# 四、报告
# ============================================================================

BAR = "=" * 64
THIN = "─" * 64


def print_header() -> None:
    print(BAR)
    print("  语音助手 回归测试")
    print(BAR)


def print_row(r: Result, name_width: int) -> None:
    status = r.status
    mark = {
        "OK": "OK", "FAIL": "FAIL", "UNKNOWN": "UNKNOWN",
        "ERROR": "ERROR", "TIMEOUT": "TIMEOUT",
    }[status]
    print(f"  {r.path.name:<{name_width}} {r.counts:>9}   {mark:<7} {r.elapsed:5.1f}s")


def print_failure_detail(r: Result) -> None:
    print()
    print(BAR)
    print(f"  失败详情：{r.path.name}  [{r.status}]")
    print(BAR)
    if r.error and not r.output.strip():
        print(r.error)
        return
    lines = r.output.rstrip("\n").splitlines()
    if len(lines) > TAIL_LINES:
        print(f"  …（省略前 {len(lines) - TAIL_LINES} 行，共 {len(lines)} 行）")
        lines = lines[-TAIL_LINES:]
    for line in lines:
        print(f"  | {line}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="run_all_tests.py",
        description="汇总运行根目录下所有 _test_*.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
示例:
  python run_all_tests.py                跑全部
  python run_all_tests.py --fast         只跑最快的几套
  python run_all_tests.py --only route   只跑名字含 route 的
  python run_all_tests.py --verbose      显示完整输出
  python run_all_tests.py --bail         第一个失败就停

退出码: 全过 0 / 有失败 1
""",
    )
    ap.add_argument("--fast", action="store_true",
                    help="只跑耗时最短的几套（跑完后按实测耗时挑，首轮取前 3）")
    ap.add_argument("--only", default="", metavar="NAME",
                    help="只跑名字匹配的套（子串匹配，可省 _test_ 前缀）")
    ap.add_argument("--verbose", action="store_true", help="打印每套的完整输出")
    ap.add_argument("--bail", action="store_true", help="第一个失败就停")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                    metavar="SEC", help=f"单套超时秒数（默认 {DEFAULT_TIMEOUT}）")
    ap.add_argument("--list", action="store_true", help="只列出会跑哪些测试")
    args = ap.parse_args(argv)

    tests = [p for p in discover() if match_name(p, args.only)]

    if not tests:
        print_header()
        if args.only:
            print(f"  没有匹配 --only {args.only!r} 的测试")
            avail = ", ".join(p.stem for p in discover()) or "（无）"
            print(f"  可用：{avail}")
        else:
            print(f"  没有找到任何 {PATTERN} 测试文件（目录：{BASE_DIR}）")
        print(BAR)
        return 1        # 「一个测试都没跑」不能算全过

    if args.list:
        for p in tests:
            print(p.name)
        return 0

    # -------- --fast：只跑最快的 3 套 --------
    #
    # 这里不能用写死的「预期快」表：实测排序和直觉经常不一致
    # （_test_result.py 只要 0.2s，比 capfix/route 快 6 倍，却排在后面）。
    # 所以改成：先用一个**极小的探针**量出每套的启动+跑完耗时，再挑前 3。
    #
    # 探针成本说明：探针就是实际跑一次。9 套测试总共 ~8s，可接受；
    # 相比「选错 3 套」（--fast 本来就是为了快，选到慢的就没意义了），
    # 这个交换是划算的。彻底省掉的办法是缓存上次耗时，但会让「首次运行」
    # 和「文件变化后」行为不一致，不值得为 8s 引入状态。
    if args.fast and len(tests) > 3:
        probe_env_note = "  （先测耗时，再挑最快的 3 套）"
        print(probe_env_note)
        probe_results = [run_one(p, args.timeout, verbose=False) for p in tests]
        ranked = sorted(zip(probe_results, tests), key=lambda pair: pair[0].elapsed)
        chosen = [p for _, p in ranked[:3]]
        # 探针里如果有失败，必须把失败一起带进来，否则 --fast 会「假装没失败」
        failed_probe = [r.path for r in probe_results if r.is_failure]
        for fp in failed_probe:
            if fp not in chosen:
                chosen.append(fp)
        order = {p: i for i, p in enumerate(tests)}
        tests = sorted(chosen, key=lambda p: order.get(p, 0))
        print()

    print_header()
    name_width = max(len(p.name) for p in tests)

    results: list[Result] = []
    interrupted = False
    for p in tests:
        try:
            r = run_one(p, args.timeout, args.verbose)
        except KeyboardInterrupt:
            interrupted = True
            print("\n  已中断（Ctrl+C）")
            break
        results.append(r)
        print_row(r, name_width)
        if args.bail and r.is_failure:
            print(f"\n  --bail：{p.name} 失败，停止后续测试")
            break

    print(THIN)

    total_pass = sum(r.passed or 0 for r in results)
    total_fail = sum(r.failed or 0 for r in results)
    total_time = sum(r.elapsed for r in results)
    bad = [r for r in results if r.is_failure]
    unknown = [r for r in results if r.status == "UNKNOWN"]

    print(f"  合计 {total_pass} 项，失败 {total_fail} 项，耗时 {total_time:.1f}s")

    # 失败脚本可能压根没打印汇总行 —— 把这类单独点名，避免「失败 0 项」误导
    if bad:
        print()
        print(f"  ❌ {len(bad)} 套失败：{', '.join(r.path.name for r in bad)}")
    elif unknown:
        print(f"  ⚠️  全部退出码正常，但 {len(unknown)} 套的输出无法解析，"
              f"已标 UNKNOWN（未计为失败）")
        print(f"     {', '.join(r.path.name for r in unknown)}")
    elif interrupted:
        print("  ⚠️  运行被中断，未完成")
    else:
        print("  ✅ 全部通过")
    print(BAR)

    # -------- 失败详情 --------
    for r in bad:
        print_failure_detail(r)

    if interrupted:
        return 1
    if bad:
        return 1
    # 全部 OK；UNKNOWN 不判失败（格式变化 ≠ 测试挂了）
    return 0


if __name__ == "__main__":
    sys.exit(main())
