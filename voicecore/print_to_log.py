"""voicecore.print_to_log —— print → log 迁移辅助器。

**只做分析和建议，绝不修改任何文件。**

职责：
1. 扫描源文件里的 `print(...)` 调用；
2. 按规则给出建议的替换写法和日志级别；
3. 分类：哪些能机械替换、哪些必须人工看一眼；
4. 输出统计报告。

命令行::

    python -m voicecore.print_to_log launcher.py lan_voice.py
    python -m voicecore.print_to_log launcher.py --json
    python -m voicecore.print_to_log launcher.py --markdown

为什么不直接改文件：`print` 里混着大量装饰性输出（`print("=" * 70)`、
空行 `print()`、`print("> ", end="", flush=True)` 做输入提示），
这些东西换成日志不但没有价值，还会把日志文件搞乱。自动改写风险大于收益。

分类规则
--------
AUTO_OK      可以机械替换：单行、无特殊参数
AUTO_REVIEW  能替换但建议看一眼：带 `end=`/`sep=`/`file=`、或含 f-string 格式化
SKIP_DECOR   不要替换：纯装饰（横幅/空行）、输入提示、`end=""` 的进度输出
MANUAL       必须人工：跨行调用、含 exc_info 需求、在上面两种之外拿不准的
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import sys
import tokenize
from collections import Counter, OrderedDict
from dataclasses import dataclass, field

__all__ = [
    "Call",
    "scan_source",
    "scan_file",
    "classify",
    "suggest_level",
    "suggest_replacement",
    "report",
    "report_text",
    "report_markdown",
    "report_json",
    "main",
]

# --------------------------------------------------------------------- 分类常量

AUTO_OK = "AUTO_OK"
AUTO_REVIEW = "AUTO_REVIEW"
SKIP_DECOR = "SKIP_DECOR"
MANUAL = "MANUAL"

KIND_LABEL = {
    AUTO_OK: "可直接替换",
    AUTO_REVIEW: "替换但需复核",
    SKIP_DECOR: "不建议替换（装饰/提示）",
    MANUAL: "必须人工判断",
}

# --------------------------------------------------------------------- 级别规则
# 从上到下匹配，先命中先用。每条是 (正则, 级别, 说明)。
_LEVEL_RULES = [
    (r"Traceback|Error|异常|失败|错误|XX\b|找不到|无法|拒绝|崩溃", "ERROR",
     "错误/失败字样"),
    (r"⚠|警告|降级|回退|回退到|偏低|可能有误|重试", "WARNING", "警告/降级字样"),
    (r"\[Tier|\bTier\b|匹配|打分|score|得分", "DEBUG", "路由内部判定"),
    (r"录音|峰值|音量|静音|麦克风|识别结果|命中|选用", "INFO", "音频/识别事件"),
    (r"已启动|已打开|已退出|完成|触发|执行", "INFO", "正常操作"),
]
_LEVEL_RULES = [(re.compile(p), lv, why) for p, lv, why in _LEVEL_RULES]

# 纯装饰：横幅、分隔线、空行
_DECOR_RE = re.compile(r'^\s*(=|─|-|\*|═){3,}\s*$')
#: print("=" * 70) 这类「字符串乘系数」的横幅
_BANNER_EXPR_RE = re.compile(r"""print\(\s*(?:f|rb|br|r|b|u|rf|fr)?['"]\s*[=─\-*═_#]{1,3}\s*['"]\s*\*\s*\d+""")
_PREFIX_RE = re.compile(r"^(?:\s*(?:f|rb|br|r|b|u|rf|fr)?['\"]|S_|\[)")


# --------------------------------------------------------------------- 数据结构

@dataclass
class Call:
    """一次 print 调用。"""

    file: str
    lineno: int
    end_lineno: int
    col: int
    col_end: int
    text: str                       # 调用源码（可能多行）
    single_line: bool
    args: list                      # [(源码文本, 是否是字符串常量)]
    kwargs: dict                    # {"end": "''", ...}
    literal: str | None             # 单一字符串常量的值（若适用）
    category: str = MANUAL
    level: str = "INFO"
    reason: str = ""
    suggestion: str = ""

    @property
    def rel_line(self) -> str:
        return f"{self.file}:{self.lineno}"

    def to_dict(self) -> dict:
        return {
            "file": self.file, "line": self.lineno, "text": self.text,
            "category": self.category, "kind": KIND_LABEL[self.category],
            "level": self.level, "reason": self.reason, "suggestion": self.suggestion,
        }


@dataclass
class Report:
    files: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    @property
    def counts(self) -> "OrderedDict[str, int]":
        c = Counter(x.category for x in self.calls)
        return OrderedDict((k, c.get(k, 0)) for k in
                           (AUTO_OK, AUTO_REVIEW, SKIP_DECOR, MANUAL))

    @property
    def total(self) -> int:
        return len(self.calls)


# --------------------------------------------------------------------- 扫描

def _is_str_const(node) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)
from voicecore import text



def _src(node, source: str) -> str:
    seg = ast.get_source_segment(source, node)
    return seg if seg is not None else ""


def scan_source(source: str, filename: str = "<string>") -> list[Call]:
    """用 AST 找出所有 `print(...)` 调用及其行/列位置。"""
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines()
    out = []

    # 收集每行被注释/字符串占用的列，用于判断"整行是不是只有这句 print"
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "print"):
            continue
        # Python 3.8+ 有 end_lineno/end_col_offset
        end_line = getattr(node, "end_lineno", node.lineno)
        end_col = getattr(node, "end_col_offset", 0) or 0
        seg = _src(node, source)
        single = end_line == node.lineno

        args = []
        for a in node.args:
            args.append((_src(a, source), _is_str_const(a)))
        kwargs = {k.arg: _src(k.value, source) for k in node.keywords if k.arg}

        literal = None
        if (len(node.args) == 1 and not node.keywords and _is_str_const(node.args[0])
                and not getattr(node.args[0], "kind", None)):
            literal = node.args[0].value

        rel = os.path.basename(filename)
        out.append(Call(
            file=rel, lineno=node.lineno, end_lineno=end_line,
            col=node.col_offset, col_end=end_col,
            text=seg, single_line=single,
            args=args, kwargs=kwargs, literal=literal,
        ))
    out.sort(key=lambda c: (c.lineno, c.col))
    return out


def scan_file(path: str) -> list[Call]:
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()
    return scan_source(src, filename=path)


# --------------------------------------------------------------------- 判定

def _line_indent(source: str, lineno: int) -> str:
    try:
        line = source.splitlines()[lineno - 1]
    except IndexError:
        return ""
    return line[: len(line) - len(line.lstrip())]


def suggest_level(call: Call) -> tuple[str, str]:
    """根据 print 的文本内容猜一个日志级别。"""
    hay = " ".join(t for t, is_lit in call.args)
    if call.literal is not None:
        hay = call.literal
    for rx, lv, why in _LEVEL_RULES:
        if rx.search(hay):
            return lv, why
    return "INFO", "默认：普通信息"


def suggest_replacement(call: Call, indent: str = "") -> str:
    """给出建议的替换代码（单行）。仅对可替换项有意义。"""
    if call.category in (SKIP_DECOR, MANUAL):
        return ""
    # 纯字符串常量 -> 保持原样作为 message
    if call.literal is not None:
        body = call.args[0][0]
        return f"{indent}log.{call.level.lower()}({body})"
    # 其它表达式：作为 %s 参数传进去，避免提前拼接
    parts = ", ".join(t for t, _ in call.args)
    return f"{indent}log.{call.level.lower()}(%s, {parts})" if parts else f"{indent}log.{call.level.lower()}()"


def classify(call: Call, source: str = "") -> Call:
    """给一次调用定分类、级别、理由和建议代码。就地在 call 上返回。"""
    indent = _line_indent(source, call.lineno) if source else ""
    lv, why = suggest_level(call)
    call.level = lv

    # ---- 1. 装饰性输出：不该进日志 ----
    if call.literal is not None:
        lit = call.literal
        if lit.strip() == "" or _DECOR_RE.match(lit):
            call.category = SKIP_DECOR
            call.reason = "空行或横幅分隔线，属于屏幕排版"
            return call
    # `print("=" * 70)` / `print("-" * 60)`：字符串常量乘系数，AST 里是
    # BinOp 而不是 Constant，用文本形态判定。
    if call.single_line and _BANNER_EXPR_RE.search(call.text):
        call.category = SKIP_DECOR
        call.reason = "横幅分隔线（字符串重复），属于屏幕排版"
        return call
    if not call.args and not call.kwargs:
        call.category = SKIP_DECOR
        call.reason = "空 print()，只用于排版换行"
        return call

    # ---- 2. 输入提示 / 进度输出 ----
    if "end" in call.kwargs:
        call.category = SKIP_DECOR
        call.reason = "带 end= 参数，是输入提示或进度输出，不能换行"
        return call
    if "file" in call.kwargs:
        call.category = AUTO_REVIEW
        call.reason = "显式指定了 file=，需确认目标流"
        call.suggestion = suggest_replacement(call, indent)
        return call

    # ---- 3. 多行调用：人工 ----
    if not call.single_line:
        call.category = MANUAL
        call.reason = "跨多行的 print，需人工改写"
        call.suggestion = suggest_replacement(call, indent)
        return call

    # ---- 4. 可替换 ----
    if call.literal is not None:
        call.category = AUTO_OK
        call.reason = f"单一字符串常量，{why}"
    else:
        call.category = AUTO_REVIEW
        call.reason = f"含格式化/多参数，建议确认级别（{why}）"
    call.suggestion = suggest_replacement(call, indent)
    return call


# --------------------------------------------------------------------- 报告

def report(paths, verbose: bool = False) -> Report:
    rep = Report()
    for p in paths:
        if not os.path.isfile(p):
            rep.errors.append(f"文件不存在：{p}")
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                src = f.read()
            calls = scan_source(src, filename=p)
        except (OSError, SyntaxError) as e:
            rep.errors.append(f"{p}: {e}")
            continue
        for c in calls:
            classify(c, src)
        rep.files.append((p, len(calls)))
        rep.calls.extend(calls)
    return rep


def _snippet(text: str, width: int = 62) -> str:
    one = " ".join(text.split())
    return one if len(one) <= width else one[: width - 1] + "…"


def report_text(rep: Report, verbose: bool = False) -> str:
    """人类可读的统计报告。"""
    buf = io.StringIO()
    w = buf.write
    total_files = len(rep.files)
    total_calls = rep.total

    w("=" * 78 + "\n")
    w(f" print → log 迁移分析报告   （{total_files} 个文件，共 {total_calls} 处 print）\n")
    w("=" * 78 + "\n\n")

    if rep.errors:
        w("[注意]\n")
        for e in rep.errors:
            w(f"  - {e}\n")
        w("\n")

    counts = rep.counts
    w("分类统计\n")
    w("-" * 78 + "\n")
    for k, label in KIND_LABEL.items():
        n = counts[k]
        pct = (n / total_calls * 100) if total_calls else 0
        bar = "█" * int(pct / 4)
        w(f"  {label:<24} {n:>4} 处  {pct:5.1f}%  {bar}\n")
    w("-" * 78 + "\n")
    w(f"  {'合计':<24} {total_calls:>4} 处\n\n")

    if len(rep.files) > 1:
        w("按文件\n")
        w("-" * 78 + "\n")
        w(f"  {'文件':<28}{'总计':>6}{'可换':>7}{'复核':>7}{'跳过':>7}{'人工':>7}\n")
        for (p, _n) in rep.files:
            sub = [c for c in rep.calls if c.file == os.path.basename(p)]
            cc = Counter(x.category for x in sub)
            w(f"  {os.path.basename(p):<28}{len(sub):>6}{cc.get(AUTO_OK,0):>7}"
              f"{cc.get(AUTO_REVIEW,0):>7}{cc.get(SKIP_DECOR,0):>7}{cc.get(MANUAL,0):>7}\n")
        w("\n")

    lv = Counter(c.level for c in rep.calls if c.category in (AUTO_OK, AUTO_REVIEW))
    if lv:
        w("建议级别分布（仅可替换项）\n")
        w("-" * 78 + "\n")
        for k in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            if lv.get(k):
                w(f"  {k:<10}{lv[k]:>4} 处\n")
        w("\n")

    # 需要人工的，逐条列出
    manual = [c for c in rep.calls if c.category == MANUAL]
    if manual:
        w("必须人工判断的\n")
        w("-" * 78 + "\n")
        for c in manual:
            w(f"  {c.rel_line:<22} {_snippet(c.text)}\n")
            w(f"  {'':<22} 理由：{c.reason}\n")
        w("\n")

    # 抽样展示可替换项
    auto = [c for c in rep.calls if c.category == AUTO_OK]
    if auto:
        show = auto if verbose else auto[:12]
        w(f"可直接替换的（显示 {len(show)}/{len(auto)}）\n")
        w("-" * 78 + "\n")
        for c in show:
            w(f"  {c.rel_line:<22} [-]{_snippet(c.text)}\n")
            w(f"  {'':<22} [+]{c.suggestion}\n")
        w("\n")

    skipped = [c for c in rep.calls if c.category == SKIP_DECOR]
    if skipped:
        w("建议保留原样的（装饰/输入提示，前 8 条）\n")
        w("-" * 78 + "\n")
        for c in skipped[:8]:
            w(f"  {c.rel_line:<22} {_snippet(c.text)}   ← {c.reason}\n")
        w("\n")

    w("=" * 78 + "\n")
    w(" 怎么用：\n")
    w("  1. 先把「可直接替换」的批量换成 log.info/log.debug（注意级别）\n")
    w("  2. 「替换但需复核」逐条确认级别，尤其 ERROR/WARNING 别乱标\n")
    w("  3. 「装饰/提示」保持 print 原样 —— 它们本来就是给人看的排版\n")
    w("  4. 「必须人工」单独看，通常是多行 f-string 或带 end= 的输入提示\n")
    w("=" * 78 + "\n")
    return buf.getvalue()


def report_markdown(rep: Report) -> str:
    """给 PR / 文档用的 markdown 版报告。"""
    out = ["# print → log 迁移分析", ""]
    out.append(f"- 文件：{len(rep.files)} 个，共 {rep.total} 处 `print`")
    out.append("")
    out.append("## 分类统计")
    out.append("")
    out.append("| 分类 | 含义 | 数量 | 占比 |")
    out.append("|---|---|---:|---:|")
    for k, label in KIND_LABEL.items():
        n = rep.counts[k]
        pct = (n / rep.total * 100) if rep.total else 0
        out.append(f"| `{k}` | {label} | {n} | {pct:.1f}% |")
    out.append("")
    manual = [c for c in rep.calls if c.category == MANUAL]
    if manual:
        out.append("## 必须人工判断")
        out.append("")
        out.append("| 位置 | 代码 | 理由 |")
        out.append("|---|---|---|")
        for c in manual:
            code = "`" + _snippet(c.text, 50).replace("|", "\\|") + "`"
            out.append(f"| `{c.rel_line}` | {code} | {c.reason} |")
        out.append("")
    auto = [c for c in rep.calls if c.category == AUTO_OK]
    if auto:
        out.append("## 可直接替换（前 20 条）")
        out.append("")
        out.append("| 位置 | 原写法 | 建议 |")
        out.append("|---|---|---|")
        for c in auto[:20]:
            out.append(f"| `{c.rel_line}` | `{_snippet(c.text, 44).replace('|','\\|')}` "
                       f"| `{_snippet(c.suggestion, 44).replace('|','\\|')}` |")
        out.append("")
    return "\n".join(out)


def report_json(rep: Report) -> str:
    return json.dumps({
        "summary": {"files": len(rep.files), "total": rep.total,
                    "counts": dict(rep.counts), "errors": rep.errors},
        "files": [{"path": p, "count": n} for p, n in rep.files],
        "calls": [c.to_dict() for c in rep.calls],
    }, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    fmt = "text"
    verbose = False
    paths = []
    for a in argv:
        if a in ("-h", "--help"):
            print(__doc__)
            return 0
        if a == "--json":
            fmt = "json"
        elif a == "--markdown" or a == "--md":
            fmt = "markdown"
        elif a in ("-v", "--verbose"):
            verbose = True
        elif a.startswith("-"):
            print(f"未知参数：{a}", file=sys.stderr)
            return 2
        else:
            paths.append(a)
    if not paths:
        paths = [p for p in ("launcher.py", "lan_voice.py") if os.path.isfile(p)]
    if not paths:
        print("没有可分析的文件。用法：python -m voicecore.print_to_log <文件...>",
              file=sys.stderr)
        return 2

    rep = report(paths, verbose=verbose)
    if fmt == "json":
        print(report_json(rep))
    elif fmt == "markdown":
        print(report_markdown(rep))
    else:
        print(report_text(rep, verbose=verbose))
    return 0 if not rep.errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
