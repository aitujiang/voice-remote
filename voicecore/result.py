# -*- coding: utf-8 -*-
"""统一返回类型 Result —— 把项目里五花八门的返回值收敛成一个形状。

背景：现在每个函数的成功/失败约定都不一样，调用方必须逐个记住——

    act_set_volume()      -> (bool, str)
    launch_and_wait()     -> bool
    transcribe()          -> str | None
    _route_whitelisted()  -> (bool, str)
    route()               -> RouteResult

本模块**不改变任何现有函数的签名**，只提供一个统一的新类型 `Result`，
以及把老写法包成 Result 的**适配器**（from_tuple / from_bool / from_optional），
让新代码可以统一写 `if r: ...  else: 看 r.code`。

设计要点：
  · frozen dataclass —— 结果一经产生就不可修改，避免「半路被改掉」的诡异 bug。
  · __bool__ 返回 ok —— `if result:` 直接可用，和老代码的 `if ok:` 习惯一致。
  · code 是机器可读的稳定标识（见错误码表），error 是给人看的中文说明。
  · detail 放补充信息（应用名、耗时、原始异常等），自由扩展。

典型用法::

    from voicecore.result import Result, E, from_tuple

    r = from_tuple(act_set_volume(50))
    if not r:
        print(f"失败[{r.code}] {r.error}")

    r2 = Result.success(value="记事本", tier=1)
    r3 = Result.fail(E.APP_NOT_FOUND, app="记事本")
"""

from dataclasses import dataclass, field, asdict, replace
from typing import Any, Callable, Dict

__all__ = [
    "Result",
    "E",
    "ErrorCode",
    "ERROR_CODES",
    "is_error_code",
    "from_tuple",
    "from_bool",
    "from_optional",
    "from_route_result",
    "to_route_result",
]


# ================================================================ 错误码

class ErrorCode:
    """错误码常量表。用类属性而不是 Enum，好处是可直接当字符串比较/序列化。

    命名规则：`大模块_具体原因`，全大写。新增码请一并加进 ERROR_CODES。
    """

    # -- 应用启动类 --
    APP_NOT_FOUND = "APP_NOT_FOUND"            # apps.json 里没有这个应用 / 索引里找不到
    APP_LAUNCH_FAILED = "APP_LAUNCH_FAILED"    # 找到配置了但启动/激活失败

    # -- UI 自动化类（engine.py） --
    UIA_NOT_FOUND = "UIA_NOT_FOUND"            # 按文字找不到控件
    UIA_TIMEOUT = "UIA_TIMEOUT"                # 等控件/等窗口超时

    # -- 音频类 --
    AUDIO_NO_DEVICE = "AUDIO_NO_DEVICE"        # 没有可用麦克风 / 设备打开失败
    AUDIO_SILENT = "AUDIO_SILENT"              # 录到的都是静音（音量太小/没说话）

    # -- 识别类（faster-whisper） --
    ASR_HALLUCINATION = "ASR_HALLUCINATION"    # 模型幻听：识别出字幕致谢之类的内容
    ASR_EMPTY = "ASR_EMPTY"                    # 识别结果为空

    # -- 搜索类（Tier 1.3 准 API） --
    SEARCH_NO_SITE = "SEARCH_NO_SITE"          # 有搜索意图但没说是哪个站
    SEARCH_NO_QUERY = "SEARCH_NO_QUERY"        # 说了站名但没给关键词

    # -- 能力/权限类 --
    CAP_NO_EXECUTOR = "CAP_NO_EXECUTOR"        # 执行器不在线（对应郊狼的 404 RECIPIENT_NOT_FOUND）
    CAP_NEED_CONFIRM = "CAP_NEED_CONFIRM"      # 危险操作，需要二次确认后才能执行

    # -- 控制流 --
    ABORTED = "ABORTED"                        # 被急停 / 用户取消
    INTERNAL = "INTERNAL"                      # 兜底：未分类的内部错误


# 所有合法错误码，供校验与测试遍历
ERROR_CODES = frozenset({
    v for k, v in vars(ErrorCode).items()
    if not k.startswith("_") and isinstance(v, str)
})

# 便捷别名：`E.APP_NOT_FOUND`
E = ErrorCode


def is_error_code(code) -> bool:
    """判断一个字符串是不是这个表里登记过的错误码。"""
    return isinstance(code, str) and code in ERROR_CODES


# ================================================================ 结果类型

@dataclass(frozen=True)
class Result:
    """统一的成功/失败结果。

    字段：
      ok      是否成功
      value   成功时的返回值（失败时通常为 None）
      error   给人看的失败说明；成功时为空串
      code    机器可读的错误码（见 ErrorCode），成功时为空串
      detail  补充信息，自由扩展

    注意这里是 **frozen**：构造之后不能再改字段。需要变体请用 replace() 或
    Result.success / Result.fail 重新造一个。
    """

    ok: bool
    value: Any = None
    error: str = ""
    code: str = ""
    detail: Dict[str, Any] = field(default_factory=dict)

    # ---- 构造快捷方式 ----

    @classmethod
    def success(cls, value=None, **detail) -> "Result":
        """造一个成功结果。额外的关键字参数进 detail。"""
        return cls(ok=True, value=value, error="", code="", detail=dict(detail))

    @classmethod
    def fail(cls, error="", code="", **detail) -> "Result":
        """造一个失败结果。

        第一个参数是**给人看的说明**（error），不是错误码——这点要和
        `from_bool`/`from_optional` 区分开。常见写法是直接传错误码常量：

            Result.fail(E.APP_NOT_FOUND)          # error 和 code 都会被填成该码

        也可以明确分开写：

            Result.fail("找不到应用「记事本」", E.APP_NOT_FOUND, app="记事本")
        """
        error = "" if error is None else str(error)
        # 只传了一个错误码常量时，error 和 code 都用它，避免出现 code 有值、
        # 而 error 是空串这种「报错但不知道报什么」的结果。
        if not code and is_error_code(error):
            code, error = error, error
        return cls(ok=False, value=None, error=error, code=str(code or ""),
                   detail=dict(detail))

    # ---- 取值 ----

    def unwrap(self) -> Any:
        """成功返回 value，失败抛异常。对标 Rust 的 unwrap。

        异常里带上错误码，方便上层统一处理。
        """
        if not self.ok:
            raise ResultError(self)
        return self.value

    def unwrap_or(self, default):
        """成功返回 value，失败返回 default（不抛异常）。"""
        return self.value if self.ok else default

    # ---- 变换 ----

    def map(self, fn: Callable[[Any], Any]) -> "Result":
        """成功的值过一遍 fn；失败原样返回（不调用 fn）。"""
        if not self.ok:
            return self
        return replace(self, value=fn(self.value))

    def map_error(self, fn: Callable[[str], str]) -> "Result":
        """只改给人看的错误说明，保留 code 和 detail。"""
        if self.ok:
            return self
        return replace(self, error=fn(self.error))

    # ---- 协议 ----

    def _identity(self):
        """用于 __eq__ / __hash__ 的稳定标识：detail 转成可哈希的排序元组。"""
        try:
            items = tuple(sorted((str(k), repr(v)) for k, v in self.detail.items()))
        except Exception:      # detail 里有不可比较的键
            items = tuple(sorted((str(k), "") for k in self.detail))
        return (self.ok, self.value, self.error, self.code, items)

    def __eq__(self, other):
        if not isinstance(other, Result):
            return NotImplemented
        return self._identity() == other._identity()

    def __hash__(self):
        # frozen=True 默认按所有字段生成 __hash__，但 detail 是 dict 不可哈希，
        # 一 hash 就 TypeError。这里按可哈希的标识算，保持 frozen 对象能进 set/dict 键。
        try:
            return hash(self._identity())
        except TypeError:
            # value 本身不可哈希时的兜底：退化为按 id 区分
            return hash((self.ok, self.error, self.code, id(self.value)))

    def __bool__(self):
        """`if result:` 等价于 `if result.ok:`，和老代码习惯一致。"""
        return bool(self.ok)

    def __iter__(self):
        """支持 `ok, value = result` 这类解包（模仿 (bool, str) 老习惯）。

        只解出 ok 和 value 两个值；要 error 请用 .error。
        这样从 (bool, str) 迁移过来的调用方改动最小。
        """
        return iter((self.ok, self.value))

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def __str__(self):
        if self.ok:
            return f"Result(ok=True, value={self.value!r})"
        code = f", code={self.code!r}" if self.code else ""
        return f"Result(ok=False, error={self.error!r}{code})"


class ResultError(Exception):
    """unwrap() 失败时抛出的异常。"""

    def __init__(self, result: Result):
        self.result = result
        super().__init__(f"unwrap 失败：{result.error}"
                         + (f" [{result.code}]" if result.code else ""))

    @property
    def code(self) -> str:
        return self.result.code

    @property
    def detail(self) -> Dict[str, Any]:
        return dict(self.result.detail)


# ================================================================ 适配器
# 目的：把老函数的返回值包成 Result，让新代码不用记每个函数的老约定。

def from_tuple(t) -> Result:
    """(bool, str) -> Result。

    兼容项目里两种老写法：
      · (ok, message)       —— message 在成功/失败时都是给人看的一句说明
      · (ok, message, data) —— 三元的也顺手支持

    规则：
      · ok=True  且 message 像消息 → value=message, error=""
      · ok=False 且 message 像消息 → value=None, error=message
      这样往返（to_tuple）不会丢信息。
    """
    if isinstance(t, Result):
        return t
    if not isinstance(t, (tuple, list)):
        raise TypeError(f"from_tuple 需要 tuple/list，收到 {type(t).__name__}")

    if len(t) == 0:
        return Result.fail("空返回元组", E.INTERNAL)
    if len(t) == 1:
        return from_bool(t[0])

    ok, msg = bool(t[0]), t[1]
    msg = "" if msg is None else str(msg)
    extra = t[2:]

    if ok:
        r = Result.success(value=msg, message=msg)
        if extra:
            r = replace(r, detail={**r.detail, "extra": list(extra)})
        return r

    return Result(ok=False, value=None, error=msg, code="",
                  detail={"raw": msg} if msg else {})


def from_bool(b, msg_ok="", msg_err="") -> Result:
    """bool -> Result。True 用 msg_ok 当 value，False 用 msg_err 当 error。"""
    if isinstance(b, Result):
        return b
    if b:
        return Result.success(value=msg_ok)
    return Result.fail(msg_err or "失败")


def from_optional(v, err="失败", code="") -> Result:
    """可选值 -> Result。None 视为失败，其余视为成功。

    err 默认 "失败"；如果传的是错误码常量（如 E.ASR_EMPTY），会同时填进 error 和 code。
    注意：0 / "" / False 都**不算** None，会当成成功的值返回。
    """
    if isinstance(v, Result):
        return v
    if v is None:
        return Result.fail(err, code)
    return Result.success(value=v)


# ================================================================ 与 RouteResult 互转
# launcher.py 里的 RouteResult 是已有类型，这里做双向转换而不去改它。
# 采用鸭子类型：只要对象有 ok/tier/matched/reason/message/elapsed/text/dry
# 这些属性就能转换，因此不会产生循环 import（result.py 不需要 import launcher）。

def from_route_result(rr, *, lazy: bool = True) -> Result:
    """launcher.RouteResult -> Result。

    · ok / message 映射到 ok / error（失败时）
    · tier 非 None 时 value = matched，方便 `不关心成功与否只想要命中了谁`
      也保留在 detail 里一份
    · dry 为 True 时 detail["dry"] = True，提醒调用方「这只是演练」

    lazy=True 时不去 import launcher，纯靠属性取值（默认）。
    """
    if rr is None:
        return Result.fail("空的 RouteResult", E.INTERNAL)
    if isinstance(rr, Result):
        return rr

    ok = bool(getattr(rr, "ok", False))
    message = getattr(rr, "message", "") or ""
    reason = getattr(rr, "reason", "") or ""
    tier = getattr(rr, "tier", None)
    matched = getattr(rr, "matched", None)
    elapsed = getattr(rr, "elapsed", 0.0)
    text = getattr(rr, "text", "")
    dry = getattr(rr, "dry", False)

    detail = {
        "tier": tier,
        "matched": matched,
        "reason": reason,
        "message": message,
        "elapsed": elapsed,
        "text": text,
        "dry": dry,
    }

    if ok:
        return Result(ok=True, value=matched, error="", code="", detail=detail)

    # 失败：优先用 reason（更接近「为什么没命中」），没有再用 message
    error = reason or message or "路由失败"
    return Result(ok=False, value=None, error=str(error),
                  code=str(getattr(rr, "code", "") or ""), detail=detail)


def to_route_result(r: Result, *, cls=None):
    """Result -> launcher.RouteResult。

    需要传入 launcher.RouteResult 类（cls），或用默认的延迟 import。
    反向转换是**有损**的：Result 里没有 tier/matched 语义时，这些字段会是 None。
    """
    if cls is None:
        # 延迟 import：只在真的要转回 RouteResult 时才碰 launcher
        try:
            from launcher import RouteResult as cls  # noqa: PLC0415
        except Exception as e:  # pragma: no cover
            raise RuntimeError(f"无法导入 launcher.RouteResult：{e}") from e

    if isinstance(r, cls):
        return r

    d = dict(r.detail or {})
    return cls(
        ok=bool(r.ok),
        tier=d.get("tier"),
        matched=d.get("matched") if d.get("matched") is not None
        else (r.value if r.ok else None),
        reason=d.get("reason", "") if r.ok else (r.error or d.get("reason", "")),
        message=d.get("message", "") if r.ok else (r.error or d.get("message", "")),
        elapsed=d.get("elapsed", 0.0),
        text=d.get("text", ""),
        dry=d.get("dry", False),
    )
