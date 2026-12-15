"""voicecore.typing_ext —— 项目公共类型的单一来源（single source of truth）。

设计原则
--------
1. **只放"跨模块共享"的类型。** 只在一个模块内部用的类型（比如某个函数私有的
   中间结果）留在那个模块里，不要搬到这里。搬进来的门槛是「≥2 个模块需要」。

2. **只用运行时零成本、零依赖的构造。** 本模块全部基于标准库 `typing`，
   不 import 任何第三方包，不 import 项目内其它模块 —— 保证它永远是最底层的
   叶子模块，可以被任何人安全 import 而不产生循环依赖。

3. **Python 3.12 基线。** 因此 `TypeAlias` / `NotRequired` / `Protocol` 等
   都可以直接从 `typing` 取，不需要 `typing_extensions`。

   注意：`TypeAlias` 是 PEP 613 的写法，在 3.12 中依然有效且被 mypy 认可，
   只是 PEP 695 的 `type X = ...` 语法更现代。本文件**保留 TypeAlias**是
   刻意的：`type` 语句是 3.12 新语法，一旦用了，所有 import 本模块的工具
   （某些 linter / 旧 IDE 插件）都可能解析失败。渐进式引入类型时，
   用最保守的语法能减少工具链摩擦。

4. **本模块不是"注解大全"。** 它是「公共契约」。加类型时先看这里有没有现成的，
   没有再考虑加进来。

使用示例
--------
    from voicecore.typing_ext import AppConfig, ScanOp, RouteLike

    def route(text: str) -> RouteLike: ...

    def scan(op: ScanOp, value: int) -> None: ...
"""

from __future__ import annotations

from typing import Literal, NotRequired, Protocol, TypeAlias, TypedDict

__all__ = [
    # ---- 标量 / 别名 ----
    "AppName",
    "TierId",
    "StartOp",
    "ScanOp",
    # ---- 结构化数据 ----
    "AppConfig",
    "PlaybookStep",
    "PlaybookConfig",
    "RouteResultDict",
    # ---- 协议（结构化子类型）----
    "ExecutorFn",
    "RouteLike",
    "Emitter",
]

# ============================================================ 标量 / 别名


AppName: TypeAlias = str
"""应用名 —— 对应 apps.json 里的顶层 key。

用 TypeAlias 而不是裸 str，是为了在签名里表达"这是一个应用名，
不是随便什么字符串"，让 mypy 能做 (str, AppName) 这种弱区分。
注意：mypy 会把 AppName 当成 str 的同义词（TypeAlias 是透明的），
所以它**不会**阻止你把任意 str 传进去 —— 它的价值在**可读性和 self-documenting**，
不在强制校验。真要强校验必须用 NewType，但那样会引入运行时包装成本，
本项目现阶段不需要。
"""


TierId: TypeAlias = int | float | None
"""路由层级标识。

`route()` 的 tier 字段实际取值：1 / 1.3 / 1.5 / 1.7 / 2，没命中时是 None。
因为 1.3、1.5、1.7 不是整数，所以这里必须是 `int | float` 而不是 `int`。
历史上代码里 tier 有无用字符串表示过的地方 —— 统一到本类型。
"""


StartOp: TypeAlias = Literal["set", "increase", "decrease"]
"""★ 规范形式的"连续量操作"三值枚举。

这是**首选**的写法。`ScanOp` 是它的宽松超集，只在解析用户输入时用。
新代码请一律用 StartOp，别用 ScanOp 的别名形式。
"""


ScanOp: TypeAlias = Literal[
    "set",
    "increase",
    "decrease",
    "set_to",
    "inc",
    "dec",
    "up",
    "down",
]
"""宽松形式的操作词，用于**接收**来路不定的输入（LLM 输出、配置、语音解析结果）。

为什么要有这个超集：郊狼协议的操作类型是 DECREASE/INCREASE/SET_TO 三种
（见 `_郊狼调研.md` §3.2），而语音/LLM 可能吐出 "up" / "down" / "inc" 等
同义词。**收的时候宽松，收完立刻归一化成 StartOp**：

    _NORMALIZE: dict[ScanOp, StartOp] = {
        "set": "set", "set_to": "set",
        "increase": "increase", "inc": "increase", "up": "increase",
        "decrease": "decrease", "dec": "decrease", "down": "decrease",
    }

不要把 ScanOp 往公共 API 的**返回**方向透传 —— 那会让调用方被迫处理 8 种情况。
"""


# ============================================================ 结构化数据


class AppConfig(TypedDict):
    """apps.json 中单个应用的配置。

    用 TypedDict 而不是 dataclass 的原因：这份数据**来自 JSON，全程以 dict
    形式流动**，转换成本高且会破坏现有代码（现有代码就是 `apps[name]["launch"]`
    这么用的）。TypedDict 是「零运行时成本的结构注解」，只影响静态检查。
    """

    aliases: list[str]
    launch: dict
    process: NotRequired[str]
    window_title: NotRequired[str]
    timeout: NotRequired[int]
    search: NotRequired[dict]


class PlaybookStep(TypedDict):
    """playbooks.json 中单个剧本步骤。

    对应 launcher.py 里的 `ACTIONS` 字典：第一步通过 `action` 字段选执行器，
    其余字段是该 action 自己的参数，所以这里用 `total=False` 承接任意额外键。
    """

    action: str


class PlaybookConfig(TypedDict):
    """playbooks.json 中单个剧本的配置。"""

    steps: list[PlaybookStep]
    keywords: NotRequired[list[str]]


class RouteResultDict(TypedDict):
    """`RouteResult.as_dict()` 的返回结构。

    RouteResult 本身有 `asdict()` 的 dataclass 分支和手写 `dict` 分支两套实现，
    这个 TypedDict 是它们的**共同契约** —— 改任何一边都要同步这里。
    """

    ok: bool
    tier: TierId
    matched: str | None
    reason: str
    message: str
    elapsed: float
    text: str
    dry: bool


# ============================================================ 协议（结构化子类型）


class ExecutorFn(Protocol):
    """剧本执行器签名。

    对应 `ACTIONS` 里那批 `lambda s, p, a, d: act_xxx(...)`。
    参数含义：
        op     —— 操作名（如 "set_volume"），函数内部一般还会再判断
        value  —— 目标值 / 主参数
        dry    —— 是否干跑；默认 False

    注意 `dry: bool = ...` 里的 `...` 是 PEP 544 规定的「有默认值」写法，
    Protocol 里不能用真实默认值。
    """

    def __call__(
        self, op: str, value: int, dry: bool = ...
    ) -> tuple[bool, str]: ...


class RouteLike(Protocol):
    """`route()` 返回值的结构化契约。

    用 Protocol 而不是让所有调用方 import RouteResult 的原因：
    RouteResult 在 launcher.py 里有**两套条件定义**（`if TYPE_CHECKING` 分支
    是 dataclass，else 分支是手写类）——直接依赖这个具体类会让类型检查器
    在两个分支上看到不同签名。用 Protocol 做**鸭子类型**，两边都满足。
    """

    ok: bool
    tier: TierId
    matched: str | None
    message: str


class Emitter(Protocol):
    """日志/事件回调接口 —— `emit` 参数的标准类型。

    现有代码传 `print`、传自定义函数、传 None 都有。标准写法：

        emit: Emitter | None = None

    实现时用 `_emit_maker(emit)` 归一化成非 None 的 Emitter 后再用。
    """

    def __call__(self, msg: str) -> None: ...
