# -*- coding: utf-8 -*-
"""voicecore.api —— 工具接口层（Tool API）

===============================================================================
这个东西是干什么的
===============================================================================

项目里有两条「使用方式」：

  ① 自然语言（给人用）
        「帮我打开一下那个记事本吧」
              ↓  route() 模糊匹配
        可能匹配到「记事本」✅，也可能匹配错 ❌

  ② 工具接口（给程序用）—— 本模块
        api.launch("记事本")
              ↓  直接调用
        一定执行 ✅

两条路的**终点是同一个执行层**（act_* 函数），所以行为一致。
区别只在入口的确定性。

===============================================================================
为什么要多这一层（而不是让外部直接调 act_*）
===============================================================================

1. 签名不统一
       act_open_app(app_name, apps, params, dry=False)   4 个参数
       act_kill(proc_name, dry=False)                     2 个参数
       act_key(step, params, dry=False)                   step 是个 dict
   外部程序不该知道这些差异。

2. 内部依赖会泄漏
   act_open_app 要求调用方自己传 `apps`（配置）和 `params`（剧本参数）。
   这是实现细节，外部不该关心。

3. 内部一改，外部全崩
   ACTIONS 是内部实现，可以自由重构；API 是承诺，必须稳定。

这一层就是「把内部零件装上一个标准插座」。

===============================================================================
怎么用
===============================================================================

    from voicecore.api import VoiceAPI

    api = VoiceAPI()

    # 精确操作（确定性强，给程序/设备用）
    api.launch("记事本")
    api.open_url("https://www.bilibili.com")
    api.search("看B站", "周杰伦")            # 全站搜
    api.search("看B站", "高数", "视频")       # 只搜视频
    api.set_volume(60)
    api.volume_up(10)
    api.press("^s")
    api.notify("完成了")
    api.stop()

    # 模糊入口（要人话时用）
    api.run_text("帮我搜一下B站周杰伦")

    # 能力表（连续量控制）
    api.set_level("音量", "increase", 10)

    # 查询
    api.list_apps()
    api.list_capabilities()

    # 每个方法都返回 Result（见 voicecore.result）
    r = api.launch("记事本")
    if r.ok:
        print(r.value)
    else:
        print(r.error, r.code)

===============================================================================
安全约定
===============================================================================

· 本模块只暴露**白名单方法**，不提供任意函数调用。
· 危险能力（能力表里 risk=DANGER/GUARDED 且超阈值）默认拒绝，
  需要调用方显式 force=True —— **force 只能由本机物理操作产生，
  绝不能由任何远程请求产生**。
· 所有操作尊重 dry=True（演练模式不碰真实硬件）。
"""

import os
import sys
import time
from urllib.parse import quote

from voicecore import actions, capabilities, config, matching, router
from voicecore.result import Result, E
from voicecore.config import normalize


# ================================================================ 参数占位

class _AutoParams(dict):
    """给 act_* 用的「空剧本参数」。

    那些函数会做 fill(text, params) 的 {槽位} 替换。
    工具接口不经过剧本，所以传一个「查不到任何键」的空 dict 即可 ——
    但要让 .get() 返回传入的默认值，否则 fill 内部可能拿 None 去 replace。
    普通 dict 已经满足，这里保留一个具名类是为了可读性和方便将来扩展。
    """

    def get(self, key, default=None):
        return super().get(key, default)


# ================================================================ 主类

class VoiceAPI:
    """给程序用的精确接口。每个方法做一件确定的事。

    线程安全说明：
      · 本类不可变配置（apps/books）在构造时加载
      · 实际执行走 act_* 的模块级函数，它们本身有各自的状态
      · 多线程并发调用请每个线程各自 new 一个，或只读方法并发
    """

    def __init__(self, apps=None, books=None, dry=False, use_ai=False):
        self.apps = apps if apps is not None else config.load_apps()
        self.books = books if books is not None else config.load_playbooks()
        self.dry = bool(dry)
        self.use_ai = bool(use_ai)
        self._params = _AutoParams()
        # 能力表确保已初始化（幂等）
        if len(capabilities.CAPS) == 0:
            capabilities._init_capabilities()

    # ------------------------------------------------------------ 内部

    def _wrap(self, tup, ok_code="", action="", **detail):
        """把 act_* 的 (bool, str) 统一成 Result。"""
        from voicecore.result import from_tuple
        r = from_tuple(tup)
        if detail or action:
            r = Result(
                ok=r.ok,
                value=r.value,
                error=r.error,
                code=r.code,
                detail=dict(detail, action=action) if action else dict(detail),
            )
        return r

    def _find_search_app(self, site):
        """按名字/别名找配了 search 的应用。返回 (应用名, search配置) 或 (None, None)。"""
        if not site:
            return None, None
        want = normalize(site)
        # 先精确匹配应用名
        for name, cfg in self.apps.items():
            if name.startswith("_") or not isinstance(cfg, dict):
                continue
            s = cfg.get("search")
            if not isinstance(s, dict):
                continue
            if normalize(name) == want:
                return name, s
        # 再匹配 search.aliases
        for name, cfg in self.apps.items():
            if name.startswith("_") or not isinstance(cfg, dict):
                continue
            s = cfg.get("search")
            if not isinstance(s, dict):
                continue
            for a in s.get("aliases") or []:
                if normalize(a) == want:
                    return name, s
        # 最后做包含匹配（「B站」→「看B站」）
        for name, cfg in self.apps.items():
            if name.startswith("_") or not isinstance(cfg, dict):
                continue
            s = cfg.get("search")
            if not isinstance(s, dict):
                continue
            if want and (want in normalize(name) or normalize(name) in want):
                return name, s
            for a in s.get("aliases") or []:
                na = normalize(a)
                if na and want and (na in want or want in na):
                    return name, s
        return None, None

    def _build_search_url(self, site, query, category=""):
        """构造搜索 URL。返回 (url, 应用名, 分类) 或 (None, 错误码, 说明)。"""
        name, s = self._find_search_app(site)
        if not name:
            return None, E.SEARCH_NO_SITE, f"没有配置搜索的平台：{site}"
        if not query:
            return None, E.SEARCH_NO_QUERY, "搜索关键词为空"

        types = s.get("types") or {}
        # 分类名做宽松匹配（「视频」/「video」/大小写）
        cat = ""
        if category:
            ncat = normalize(category)
            for k in types:
                if k and normalize(k) == ncat:
                    cat = k
                    break
            else:
                if ncat in ("全部", "all", "全站"):
                    cat = ""
                else:
                    # 指定了不存在的分类 → 明确报错，不悄悄退回全站
                    avail = [k for k in types if k]
                    return (None, E.SEARCH_NO_QUERY,
                            f"「{name}」没有「{category}」这个分类，"
                            f"可选：{'/'.join(avail) if avail else '仅全站'}")

        tpl = types.get(cat) or types.get("") or ""
        if not tpl:
            return None, E.SEARCH_NO_SITE, f"「{name}」没配置搜索地址"
        return tpl.replace("{query}", quote(str(query))), name, cat

    # ------------------------------------------------------------ 精确操作

    def launch(self, app_name):
        """打开程序/网页（走配置里的 launch）。"""
        if not app_name:
            return Result.fail("应用名为空", E.APP_NOT_FOUND, action="launch")
        try:
            ok, msg = actions.act_open_app(app_name, self.apps, self._params, self.dry)
        except Exception as e:
            return Result.fail(f"启动异常：{e}", E.INTERNAL, action="launch")
        code = "" if ok else E.APP_LAUNCH_FAILED
        return Result(ok=ok, value=app_name, error="" if ok else msg,
                      code=code, detail={"action": "launch", "app": app_name})

    def open_url(self, url):
        """打开网页。"""
        if not url:
            return Result.fail("URL 为空", E.INTERNAL, action="open_url")
        try:
            ok, msg = actions.act_open_url(url, self._params, self.dry)
        except Exception as e:
            return Result.fail(f"打开异常：{e}", E.INTERNAL, action="open_url")
        return Result(ok=ok, value=url, error="" if ok else msg,
                      code="" if ok else E.INTERNAL,
                      detail={"action": "open_url", "url": url})

    def search(self, site, query, category=""):
        """在指定站点搜索。

        site      应用名或别名：「看B站」「b站」「哔哩哔哩」
        query     关键词
        category  分类（可选）：「视频」「番剧」…，空=全站
        """
        url, a, b = self._build_search_url(site, query, category)
        if url is None:
            return Result.fail(b, a, action="search",
                               site=site, query=query, category=category)
        r = self.open_url(url)
        return Result(ok=r.ok, value=url, error=r.error, code=r.code,
                      detail={"action": "search", "site": a, "category": b,
                              "query": query})

    def set_volume(self, value):
        """把音量设为指定值（会按上限截断）。"""
        return self._volume("set", value)

    def volume_up(self, step=10):
        """音量加。"""
        return self._volume("increase", step)

    def volume_down(self, step=10):
        """音量减。"""
        return self._volume("decrease", step)

    def _volume(self, op, amount):
        try:
            ok, msg = actions.act_set_volume(amount, self.dry, op=op)
        except Exception as e:
            return Result.fail(f"调音量异常：{e}", E.INTERNAL, action="volume")
        return Result(ok=ok, value=amount, error="" if ok else msg,
                      code="" if ok else E.INTERNAL,
                      detail={"action": "volume", "op": op, "amount": amount})

    def set_level(self, capability, op, amount=None, force=False):
        """调一个「能力」（连续量）。例如 set_level("音量", "increase", 10)。"""
        cap = capabilities.CAPS.find_by_name(capability)
        if cap is None:
            return Result.fail(f"没有这个能力：{capability}", E.CAP_NO_EXECUTOR,
                               action="set_level", capability=capability)
        try:
            ok, msg = capabilities.apply_capability(
                cap, op, amount, dry=self.dry, force=force)
        except Exception as e:
            return Result.fail(f"能力执行异常：{e}", E.INTERNAL, action="set_level")
        code = "" if ok else (E.CAP_NEED_CONFIRM if "确认" in (msg or "") else E.INTERNAL)
        return Result(ok=ok, value=cap.value, error="" if ok else msg, code=code,
                      detail={"action": "set_level", "capability": cap.name,
                              "op": op, "amount": amount})

    def press(self, keys, window=""):
        """按键。keys 用 `^s` 这种写法（^=Ctrl, %=Alt, +=Shift）。"""
        step = {"keys": keys, "window": window}
        try:
            ok, msg = actions.act_key(step, self._params, self.dry)
        except Exception as e:
            return Result.fail(f"按键异常：{e}", E.INTERNAL, action="press")
        return Result(ok=ok, value=keys, error="" if ok else msg,
                      code="" if ok else E.UIA_NOT_FOUND,
                      detail={"action": "press", "keys": keys})

    def click(self, target, window=""):
        """按文字找控件并点击。"""
        step = {"target": target, "window": window}
        try:
            ok, msg = actions.act_click(step, self._params, self.dry)
        except Exception as e:
            return Result.fail(f"点击异常：{e}", E.INTERNAL, action="click")
        return Result(ok=ok, value=target, error="" if ok else msg,
                      code="" if ok else E.UIA_NOT_FOUND,
                      detail={"action": "click", "target": target})

    def type_text(self, text):
        """向当前焦点输入文字。"""
        step = {"text": text}
        try:
            ok, msg = actions.act_input(step, self._params, self.dry)
        except Exception as e:
            return Result.fail(f"输入异常：{e}", E.INTERNAL, action="type_text")
        return Result(ok=ok, value=text, error="" if ok else msg,
                      code="" if ok else E.UIA_NOT_FOUND,
                      detail={"action": "type_text"})

    def focus(self, app_name):
        """切换到某个程序的窗口。"""
        try:
            ok, msg = actions.act_focus(app_name, self.apps, self._params, self.dry)
        except Exception as e:
            return Result.fail(f"切换窗口异常：{e}", E.INTERNAL, action="focus")
        return Result(ok=ok, value=app_name, error="" if ok else msg,
                      code="" if ok else E.APP_NOT_FOUND,
                      detail={"action": "focus", "app": app_name})

    def kill(self, proc_name):
        """结束进程。⚠ 破坏性操作。"""
        try:
            ok, msg = actions.act_kill(proc_name, self.dry)
        except Exception as e:
            return Result.fail(f"结束进程异常：{e}", E.INTERNAL, action="kill")
        return Result(ok=ok, value=proc_name, error="" if ok else msg,
                      code="" if ok else E.INTERNAL,
                      detail={"action": "kill", "process": proc_name})

    def notify(self, text):
        """弹通知。"""
        try:
            ok, msg = actions.act_notify(text, self.dry)
        except Exception as e:
            return Result.fail(f"通知异常：{e}", E.INTERNAL, action="notify")
        return Result(ok=ok, value=text, error="" if ok else msg,
                      code="" if ok else E.INTERNAL,
                      detail={"action": "notify"})

    def stop(self):
        """双层急停：取消在途命令 + 状态归零。"""
        try:
            ok, msg = actions.emergency_stop(dry=self.dry)
        except Exception as e:
            return Result.fail(f"急停异常：{e}", E.INTERNAL, action="stop")
        return Result(ok=ok, value="", error="" if ok else msg,
                      code="" if ok else E.ABORTED,
                      detail={"action": "stop"})

    def playbook(self, name, **params):
        """跑一个剧本。name 见 playbooks.json。"""
        book = (self.books or {}).get(name)
        if not isinstance(book, dict):
            avail = [k for k in (self.books or {}) if not k.startswith("_")]
            return Result.fail(f"没有这个剧本：{name}（可用：{'/'.join(avail)}）",
                               E.INTERNAL, action="playbook", name=name)
        try:
            ok, msg = router.run_playbook(name, book, params, self.apps, dry=self.dry)
        except Exception as e:
            return Result.fail(f"剧本异常：{e}", E.INTERNAL, action="playbook")
        return Result(ok=ok, value=name, error="" if ok else msg,
                      code="" if ok else E.INTERNAL,
                      detail={"action": "playbook", "name": name, "params": params})

    # ------------------------------------------------------------ 模糊入口

    def run_text(self, text):
        """走完整路由（自然语言）。等价于语音识别的结果直接喂进来。"""
        if not text:
            return Result.fail("文本为空", E.ASR_EMPTY, action="run_text")
        try:
            r = router.route(text, self.apps, self.books,
                             dry=self.dry, use_ai=self.use_ai)
        except Exception as e:
            return Result.fail(f"路由异常：{e}", E.INTERNAL, action="run_text")
        return Result(
            ok=bool(r.ok),
            value=r.matched,
            error="" if r.ok else (r.reason or r.message or "未匹配"),
            code="",
            detail={"action": "run_text", "text": text, "tier": r.tier,
                    "matched": r.matched, "message": r.message})

    # ------------------------------------------------------------ 查询

    def list_apps(self):
        """所有已配置应用（不含 _ 开头的注释键）。"""
        return [k for k in (self.apps or {}) if not k.startswith("_")]

    def list_capabilities(self):
        """所有能力及其当前值/上限。"""
        out = []
        for c in capabilities.CAPS.all():
            item = {"name": c.name, "kind": c.kind, "risk": c.risk,
                    "targets": list(c.targets),
                    "executable": any(t in capabilities.EXECUTORS for t in c.targets)}
            if c.level is not None:
                item["value"] = c.value
                item["limit"] = c.limit
                item["min"] = c.level.min_value
            out.append(item)
        return out

    def list_playbooks(self):
        """所有剧本名。"""
        return [k for k in (self.books or {}) if not k.startswith("_")]

    def list_search_sites(self):
        """所有支持准 API 搜索的平台及其分类。"""
        out = []
        for name, cfg in (self.apps or {}).items():
            if name.startswith("_") or not isinstance(cfg, dict):
                continue
            s = cfg.get("search")
            if not isinstance(s, dict):
                continue
            out.append({"app": name,
                        "aliases": list(s.get("aliases") or []),
                        "categories": [k for k in (s.get("types") or {}) if k]})
        return out

    def status(self):
        """当前状态摘要（给外部监控/调试用）。"""
        return {
            "apps": len(self.list_apps()),
            "search_sites": len(self.list_search_sites()),
            "capabilities": len(capabilities.CAPS.all()),
            "playbooks": len(self.list_playbooks()),
            "dry": self.dry,
            "volume": (capabilities.CAPS.get("音量").value
                       if capabilities.CAPS.get("音量") else None),
        }

    # ------------------------------------------------------------ Home Assistant
    #
    # 全屋设备控制。真正的实现在 voicecore.homeassistant（纯标准库 urllib），
    # 这里只是一层薄封装 + 配置读取。
    #
    # 配置从 apps.json 的 _环境 里读：
    #     "ha_url":   "http://192.168.1.10:8123"
    #     "ha_token": "<HA 个人资料页生成的长效令牌>"
    #
    # 注意：`self.dry` 会透传给 HomeAssistant —— dry 模式下不会真的开关设备。

    def homeassistant(self, base_url=None, token=None):
        """拿到 HomeAssistant 客户端（懒加载，同一个 API 实例复用）。

        返回 HomeAssistant 实例本身（不是 Result）——因为这是「造一个工具」，
        不是「做一件事」。配置缺失时**不在这里报错**，而在真正调用
        ha_ping/ha_turn_on 时返回 HA_NO_CONFIG，这样调用方可以先生成客户端。

        显式传 base_url / token 可以绕过配置（测试时用）。注入过的值会记住，
        之后无参调用 `self.homeassistant()` 会继续复用，不会被 _环境 覆盖。
        """
        from voicecore.homeassistant import HomeAssistant

        # 显式传了就用手上的，没传的先看之前注入过的，最后才读 _环境
        if base_url is None:
            base_url = getattr(self, "_ha_url", None)
            if base_url is None:
                base_url = config.get_env().get("ha_url", "") or ""
        if token is None:
            token = getattr(self, "_ha_token", None)
            if token is None:
                token = config.get_env().get("ha_token", "") or ""

        # 记住这次用的配置，供后面无参调用复用
        self._ha_url = str(base_url)
        self._ha_token = str(token)

        # 配置没变就复用，避免每次调用都新建
        key = (str(base_url), str(token), self.dry)
        cached = getattr(self, "_ha", None)
        if cached is not None and getattr(self, "_ha_key", None) == key:
            return cached

        ha = HomeAssistant(base_url=base_url, token=token, dry=self.dry)
        self._ha = ha
        self._ha_key = key
        return ha

    def ha_ping(self):
        """测 Home Assistant 连通性。"""
        try:
            return self.homeassistant().ping()
        except Exception as e:                                    # noqa: BLE001
            return Result.fail(f"HA 初始化失败：{e}", "HA_NO_CONFIG",
                               action="ha_ping")

    def ha_turn_on(self, entity):
        """打开一个 HA 实体，如 "light.living_room"。"""
        try:
            r = self.homeassistant().turn_on(entity)
        except Exception as e:                                    # noqa: BLE001
            return Result.fail(f"HA 调用失败：{e}", "HA_UNREACHABLE",
                               action="ha_turn_on", entity=entity)
        return Result(ok=r.ok, value=r.value, error=r.error, code=r.code,
                      detail=dict(r.detail, action="ha_turn_on", entity=entity))

    def ha_turn_off(self, entity):
        """关闭一个 HA 实体。"""
        try:
            r = self.homeassistant().turn_off(entity)
        except Exception as e:                                    # noqa: BLE001
            return Result.fail(f"HA 调用失败：{e}", "HA_UNREACHABLE",
                               action="ha_turn_off", entity=entity)
        return Result(ok=r.ok, value=r.value, error=r.error, code=r.code,
                      detail=dict(r.detail, action="ha_turn_off", entity=entity))

    def ha_set_brightness(self, entity, pct):
        """设灯亮度（0-100）。"""
        try:
            r = self.homeassistant().set_brightness(entity, pct)
        except Exception as e:                                    # noqa: BLE001
            return Result.fail(f"HA 调用失败：{e}", "HA_UNREACHABLE",
                               action="ha_set_brightness", entity=entity)
        return Result(ok=r.ok, value=r.value, error=r.error, code=r.code,
                      detail=dict(r.detail, action="ha_set_brightness",
                                  entity=entity, pct=pct))
