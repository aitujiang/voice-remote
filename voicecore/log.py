"""voicecore.log —— 语音助手的分级日志系统。

设计目标（按重要性排序）：

1. **控制台逐字不变**。项目里 113 处 print 输出的是给人看的固定格式
   （`  [Tier 1] 记事本  (精确匹配「记事本」)` 等），用户和测试都盯着它。
   本模块的控制台通道只输出 ``record.msg % record.args``，**不附加任何
   时间戳/级别/模块名前缀**，所以把 ``print(x)`` 换成 ``log.info(x)`` 之后
   屏幕上的字一个都不变。

2. **文件通道带完整上下文**：时间戳、级别、模块名:行号、线程名。

3. **线程安全**。所有 Handler 都是 ``logging.Handler`` 的子类，写入被
   Handler 自带的 RLock 串行化；「写文件 + 切日期」在同一个锁里完成，
   不会出现两个线程各写各的文件。

4. **日期分文件**：``logs/voice_YYYYMMDD.log``，跨零点自动切换，不需要
   额外的定时线程。

用法::

    from voicecore.log import get_logger, setup_logging

    setup_logging(level="INFO", log_dir="logs", console=True)
    log = get_logger(__name__)

    log.info("已启动 %s", name)           # 延迟格式化
    log.tier(1, "记事本", "精确匹配")      # 项目专用：路由命中
    log.audio("录音", dur=1.2, peak=3200)  # 项目专用：音频事件

`setup_logging()` 幂等，重复调用只会更新级别；也可以随时再调一次调级别。
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from datetime import date

__all__ = [
    "get_logger",
    "setup_logging",
    "shutdown_logging",
    "DailyFileHandler",
    "ConsoleHandler",
    "VoiceLogger",
    "VoiceContextFilter",
    "ROOT_NAME",
    "LEVELS",
]

ROOT_NAME = "voice"

LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "FATAL": logging.CRITICAL,
}

# 文件行格式： 2026-12-07 07:20:01 [INFO] router.py:123 [MainThread] xxxxx
FILE_FORMAT = "%(asctime)s [%(levelname)s] %(filename)s:%(lineno)d [%(threadName)s] %(message)s"
FILE_DATEFMT = "%Y-%m-%d %H:%M:%S"

#: 设成环境变量里的这个值可以让日志级别"全静音"（用于测试）
_SILENT = 0


# --------------------------------------------------------------------- 格式化
class VoiceContextFilter(logging.Filter):
    """给自定义的事件类型补 tier/audio 需要的上下文。

    普通日志直接放行。`log.tier()` / `log.audio()` 走 `_ensure_context()`
    把结构化的字段塞进 record 的 `ctx` 里，控制台和文件两个 Handler 各自
    决定怎么渲染——这样两条通道能用同一份数据、却输出不同形态。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "ctx"):
            record.ctx = None
        return True


# --------------------------------------------------------------------- Handler
class ConsoleHandler(logging.Handler):
    """给人看的通道：**只输出消息本身**，逐字复刻 print 的观感。

    - 不打印时间戳/级别/模块名（原来 print 就没有这些）
    - 换行符跟着 record 走：print 里一句 `print()` 是空行，`print("x")`
      是一个换行，这里都保持一致
    - 可选着色（只在真正的终端里生效；重定向到文件/管道时不着色，
      否则测试捕获到的字符串里会混进 ANSI 转义序列）

    每条日志的「一个逻辑行」整体一次 `write` 出去，避免多线程把半行插进来。
    """

    def __init__(self, stream=None, color: bool | None = None):
        super().__init__()
        # stream=None 表示"跟随 sys.stdout"，和 print 的语义一致：
        # 每次输出时重新取，这样重定向 / 测试替换 sys.stdout 都能生效。
        self._fixed_stream = stream
        self._lock = threading.RLock()
        if color is None:
            color = _stream_supports_color(self.stream if stream is not None else None)
        self.color = color

    @property
    def stream(self):
        return self._fixed_stream if self._fixed_stream is not None else sys.stdout

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info and not record.ctx:
                msg = msg + "\n" + logging.Formatter().formatException(record.exc_info)
            if self.color and record.levelno >= logging.WARNING:
                msg = _colorize(msg, record.levelno)
            # 原来 print() 自带换行；这里补一个，并且一次写入
            out = self.stream
            with self._lock:
                out.write(msg + "\n")
                if hasattr(out, "flush"):
                    out.flush()
        except Exception:
            self.handleError(record)


class DailyFileHandler(logging.Handler):
    """按日期分文件：``<log_dir>/voice_YYYYMMDD.log``。

    每次 emit 在 Handler 自己的锁里检查日期；日期变了就换文件。
    因为是「检查+写入」在同一把锁内完成，多线程下既不会写乱，也不会
    在同一时刻开两个文件。

    文件以 UTF-8、行缓冲打开；`delay=True` 时不写日志就不产生文件。
    """

    def __init__(self, log_dir: str = "logs", prefix: str = "voice",
                 encoding: str = "utf-8", delay: bool = True):
        super().__init__()
        self.log_dir = log_dir
        self.prefix = prefix
        self.encoding = encoding
        self.delay = delay
        self._stream = None
        self._date = None
        self.current_path = None
        if not delay:
            self._open_for_today()

    # -- 内部 ----------------------------------------------------------
    def _today(self) -> str:
        return date.today().strftime("%Y%m%d")

    def _path_for(self, day: str) -> str:
        return os.path.join(self.log_dir, f"{self.prefix}_{day}.log")

    def _open_for_today(self) -> None:
        """在当前日期上开文件。调用方必须已经持有 self.lock 或还没发布。"""
        day = self._today()
        if self._stream is not None and day == self._date:
            return
        self._close_unlocked()
        os.makedirs(self.log_dir, exist_ok=True)
        path = self._path_for(day)
        self._stream = open(path, "a", encoding=self.encoding, buffering=1)
        self._date = day
        self.current_path = path

    def _close_unlocked(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception:
                pass
        self._stream = None

    # -- logging.Handler ----------------------------------------------
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with self.lock:                 # Handler 自带的锁
                self._open_for_today()      # 顺手处理跨零点
                if self._stream is not None:
                    self._stream.write(msg + "\n")
                    self._stream.flush()
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self.lock:
            self._close_unlocked()
        super().close()


# --------------------------------------------------------------------- 工具
def _stream_supports_color(stream) -> bool:
    """只有真终端才着色；StringIO / 管道 / 重定向一律关闭。"""
    if stream is sys.__stdout__ or stream is sys.__stderr__:
        isatty = getattr(stream, "isatty", None)
        try:
            return bool(isatty and isatty())
        except Exception:
            return False
    return False


_ANSI = {
    logging.WARNING: "\033[33m",   # 黄
    logging.ERROR: "\033[31m",     # 红
    logging.CRITICAL: "\033[1;31m",  # 亮红
}
_RESET = "\033[0m"
from voicecore import router



def _colorize(text: str, levelno: int) -> str:
    code = _ANSI.get(levelno)
    if not code:
        return text
    return f"{code}{text}{_RESET}"


# --------------------------------------------------------------------- 专用格式
def _fmt_tier(tier, name, reason, extra=None) -> str:
    """生成 `  [Tier 1] 记事本  (精确匹配「记事本」)` 这种行。

    刻意和 launcher.py 里 `out(f"  [Tier {t}] {name}  ({reason})")` 一致：
    这样把路由命中改成 log.tier() 之后，控制台输出不变。
    """
    try:
        label = ("%g" % float(tier)) if tier is not None else "?"
    except (TypeError, ValueError):
        label = str(tier)
    text = f"  [Tier {label}] {name}  ({reason})"
    if extra:
        # extra 原样追加（已经带着前导空格的字符串，或 dict）
        if isinstance(extra, dict):
            text += "  " + " ".join(f"{k}={v}" for k, v in extra.items())
        else:
            text += str(extra)
    return text


#: 音频字段名 -> 屏幕上显示的中文标签。
#: 屏幕格式必须和原 print 一样（`  录音 1.2s  峰值 3200`），所以参数名可以
#: 用英文（好写、好查），但渲染成中文标签。
_AUDIO_LABELS = {
    "dur": None,        # 特殊：`1.2s`
    "peak": "峰值",
    "value": "音量",
    "idx": "设备",
    "name": "名称",
    "thr": "阈值",
    "count": "数量",
}


def _fmt_audio(action, **fields) -> str:
    """生成 `  录音 1.2s  峰值 3200` 这种行。

    约定（对照原代码 `print(f"  录音 {dur:.1f}s  峰值 {peak:.0f}")`）：
      - 行首两个空格，`action` 与第一个时间字段之间是**一个**空格
      - `dur` 用 1 位小数并带 s
      - `peak` 等已知字段渲染成中文标签，数值取整
      - 未知字段原样输出 `key value`
    """
    # action 和第一个字段共享一个空格；之后的字段之间是两个空格。
    # 这样 `录音` + dur 得到 "  录音 1.2s"，`音量` + value 得到 "  音量 音量 60"
    head = f"  {action}"
    tail: list[str] = []
    first = True
    for key, val in fields.items():
        if key == "dur":
            shown = f"{float(val):.1f}s"
        else:
            label = _AUDIO_LABELS.get(key, key)
            numeric = f"{val:.0f}" if isinstance(val, float) else f"{val}"
            shown = f"{label} {numeric}"
        if first:
            head += f" {shown}"
            first = False
        else:
            tail.append(shown)
    return "  ".join([head] + tail)


# --------------------------------------------------------------------- 日志器
class VoiceLogger(logging.Logger):
    """在标准 Logger 之上加了两个项目专用的便捷方法。

    因为是 `logging.Logger` 的子类，所以 `setLevel` / `isEnabledFor` /
    多线程加锁 / Handler 分发全部沿用标准库实现，没有自造轮子。
    """

    # -- 项目专用 ------------------------------------------------------
    def tier(self, tier, name, reason="", extra=None, *,
             ok: bool | None = None) -> None:
        """记录一次路由命中。

        tier   1 / 1.25 / 1.3 / 1.5 / 1.7 / 2 ...
        name   命中的应用名 / 剧本名 / 能力名
        reason 为什么命中，如「精确匹配「记事本」」
        ok     可选；给了就按成功/失败选级别（默认 INFO / 失败 WARNING）
        """
        msg = _fmt_tier(tier, name, reason, extra)
        level = logging.INFO
        if ok is False:
            level = logging.WARNING
        elif ok is True:
            level = logging.INFO
        self.log(level, msg, stacklevel=_caller_stacklevel(),
                 extra={"ctx": {"kind": "tier", "tier": tier,
                                "name": name, "reason": reason,
                                "ok": ok}})

    def audio(self, action, *, dur=None, peak=None, **fields) -> None:
        """记录一次音频事件。

        `dur` 秒、`peak` 峰值，其余字段按 `_AUDIO_LABELS` 渲染成中文标签。
        渲染结果和原来的 print 逐字一致，例如::

            log.audio("录音", dur=1.2, peak=3200)   →   "  录音 1.2s  峰值 3200"
        """
        kw = dict(fields)
        if dur is not None:
            kw = {"dur": dur, **kw}
        if peak is not None:
            kw["peak"] = peak
        msg = _fmt_audio(action, **kw)
        self.log(logging.INFO, msg, stacklevel=_caller_stacklevel(), extra={
            "ctx": {"kind": "audio", "action": action, "fields": kw}})

    # -- 和 print 对齐的参数语义 ----------------------------------------
    def info(self, msg, *args, **kwargs):
        self._printlike(logging.INFO, msg, args, kwargs)

    def debug(self, msg, *args, **kwargs):
        self._printlike(logging.DEBUG, msg, args, kwargs)

    def warning(self, msg, *args, **kwargs):
        self._printlike(logging.WARNING, msg, args, kwargs)

    def error(self, msg, *args, **kwargs):
        self._printlike(logging.ERROR, msg, args, kwargs)

    def critical(self, msg, *args, **kwargs):
        self._printlike(logging.CRITICAL, msg, args, kwargs)

    _FORMAT_HINT = re.compile(r"%[-#0 +]*(\d+|\*)?(?:\.(\d+|\*))?[hlL]?[diouxXeEfFgGcrsa%]")

    def _printlike(self, level: int, msg, args: tuple, kwargs: dict) -> None:
        """让 `log.info(x, y)` 和 `print(x, y)` 结果一致。

        标准库把 `msg` 当格式串、`args` 填 `%s`。但把 `print(123)` 这样的
        调用直接换过来时，参数语义会变。这里做两件事：

          · msg 不是 str           → 按 print 的写法用空格拼（`sep` 可改）
          · msg 是 str 且无 % 占位符 → 同样按 print 拼，避免静默丢参数
          · 否则                    → 走标准日志的延迟格式化

        所以 `log.info("已启动 %s", name)` 依旧是延迟格式化，
        `log.info("纯消息")` 和 `log.info([1, 2])` 都和 print 一致。
        """
        if kwargs.get("exc_info") is not None or kwargs.get("stack_info"):
            # 带堆栈的调用不参与融合，原样交给标准实现
            self.log(level, msg, *args, **kwargs)
            return

        sep = kwargs.pop("sep", " ")
        # 让文件里的 filename:lineno 指向**调用方**，而不是 log.py 里的包装。
        # _printlike 的帧序是 _printlike ← info ← caller，所以起点给 3。
        kwargs.setdefault("stacklevel", _caller_stacklevel())
        if not isinstance(msg, str) or not self._FORMAT_HINT.search(msg) and args:
            try:
                text = sep.join(str(x) for x in (msg,) + tuple(args))
            except Exception:
                text = str(msg)
            self.log(level, "%s", text, **kwargs)
        else:
            self.log(level, msg, *args, **kwargs)

    def ok(self, msg, *args, **kwargs) -> None:
        """等价于 info。提供它只是让调用点读起来更自然：`log.ok(msg)`。"""
        self.info(msg, *args, **kwargs)

    # -- 兼容「整行原样输出」 ------------------------------------------
    def raw(self, msg="", *args, level: int = logging.INFO) -> None:
        """原样输出一行（含换行），用于横幅 `===== 60` 这类装饰性输出。"""
        self.log(level, "%s", msg, stacklevel=_caller_stacklevel())


#: 让 `logging.getLogger("voice.xxx")` 返回 VoiceLogger
logging.setLoggerClass(VoiceLogger)


def _caller_stacklevel(max_hops: int = 10) -> int:
    """算出传给 `Logger.log(..., stacklevel=n)` 的值，让文件里记录真实调用点。

    `Logger.log` 的语义（实测）：
        n=1 → 调用 log() 的那一帧
        n=2 → 它的上一帧 …

    做法：从**调用本函数的那个方法**（_printlike / tier / audio / raw）
    开始往上走，找到第一个不属于 log.py 的帧，它相对该方法的层数就是答案。

    因为上面这些方法都是在本方法内部调用 `log()`，所以
    「相对该方法」≡「相对 log() 的调用点」，直接用即可。
    """
    frame = sys._getframe(1)      # 调用本函数的方法帧
    hops = 1                      # 该帧自己 → stacklevel=1
    while frame is not None and hops <= max_hops:
        if os.path.basename(frame.f_code.co_filename) != "log.py":
            return hops
        frame = frame.f_back
        hops += 1
    return 1


def get_logger(name: str | None = None) -> VoiceLogger:
    """取一个项目日志器。

    - `get_logger()`、`get_logger(__name__)` 会被归到 `voice.<模块名>` 下
    - 传进来的名字已经在 `voice.` 命名空间里则原样使用
    - 返回对象保证是 VoiceLogger（即使它是先前被别的代码创建的标准 Logger）

    名字里的 `__main__` 统一记成 `main`，因为 launcher.py 直接运行时
    模块名就是 `__main__`，写进日志不好认。

    **未调用 setup_logging 时的行为**：自动挂一个「只输出消息本身」的
    控制台通道（等价于原来的 print）。这样任何入口——包括被测试或
    lan_voice 直接调用的函数——都不会因为没初始化日志而静默丢输出。
    一旦调用 setup_logging()，这个兜底通道会被替换成正式的
    「控制台 + 文件」双通道。
    """
    if not name:
        full = ROOT_NAME
    elif name == ROOT_NAME or name.startswith(ROOT_NAME + "."):
        full = name
    else:
        full = f"{ROOT_NAME}.{name}"
    full = full.replace(".__main__", ".main")
    logger = logging.getLogger(full)
    if not isinstance(logger, VoiceLogger):
        # 已经被别处以标准 Logger 创建过 —— 就地升级类，而不是换一个新对象，
        # 否则已经拿到的引用会跟新 logger 断开。
        logger.__class__ = VoiceLogger
    _ensure_fallback_handler()
    return logger


def _ensure_fallback_handler() -> None:
    """没走过 setup_logging 时，给根 logger 一个 print 等价的控制台通道。

    幂等：已经被 setup_logging 装配过就什么都不做。
    """
    if _configured:
        return
    root = logging.getLogger(ROOT_NAME)
    for h in root.handlers:
        if isinstance(h, ConsoleHandler):
            return
    with _setup_lock:
        if _configured:
            return
        for h in root.handlers:
            if isinstance(h, ConsoleHandler):
                return
        root.setLevel(logging.DEBUG)
        root.propagate = False
        ch = ConsoleHandler(stream=None, color=None)
        ch.setLevel(logging.DEBUG)
        ch.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(ch)


# --------------------------------------------------------------------- 装配
_configured = False
_setup_lock = threading.RLock()


def setup_logging(level="INFO", log_dir="logs", console=True, *,
                  file=True, color=None, encoding="utf-8",
                  stream=None, fmt=FILE_FORMAT, datefmt=FILE_DATEFMT) -> logging.Logger:
    """装配双通道日志。幂等：重复调用只更新参数。

    level   "DEBUG"/"INFO"/... 或 logging.INFO；None 表示不改
    log_dir 文件日志目录，默认 "logs"（相对当前工作目录）
    console 是否开控制台通道
    file    是否开文件通道
    color   控制台着色；None = 自动（仅真实终端）
    stream  控制台输出流，默认 sys.stdout（测试里可传 StringIO）

    返回根日志器 `logging.getLogger("voice")`。
    """
    global _configured
    root = logging.getLogger(ROOT_NAME)
    root.setLevel(logging.DEBUG)          # 真正的过滤交给各 Handler
    root.propagate = False                # 不要漏到 root，避免重复输出

    with _setup_lock:
        # 清掉上一次装配的通道（幂等，也避免重复写文件）
        for h in list(root.handlers):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

        ctx_filter = VoiceContextFilter()

        if console:
            ch = ConsoleHandler(stream=stream, color=color)
            ch.setLevel(_to_level(level))
            ch.setFormatter(logging.Formatter("%(message)s"))
            ch.addFilter(ctx_filter)
            root.addHandler(ch)

        if file:
            fh = DailyFileHandler(log_dir=log_dir, encoding=encoding, delay=True)
            fh.setLevel(_to_level(level))
            fh.setFormatter(logging.Formatter(fmt, datefmt=datefmt))
            fh.addFilter(ctx_filter)
            root.addHandler(fh)

        _configured = True
    return root


def _to_level(level) -> int:
    if level is None:
        return logging.INFO
    if isinstance(level, int):
        return level
    key = str(level).strip().upper()
    if key in LEVELS:
        return LEVELS[key]
    if key.lstrip("-").isdigit():
        return int(key)
    raise ValueError(f"未知日志级别：{level!r}（可用：DEBUG/INFO/WARNING/ERROR/CRITICAL）")


def shutdown_logging() -> None:
    """关掉所有通道并 flush。进程退出前或测试收尾时调用。"""
    root = logging.getLogger(ROOT_NAME)
    with _setup_lock:
        for h in list(root.handlers):
            try:
                h.flush()
            except Exception:
                pass
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass


def is_configured() -> bool:
    return _configured
