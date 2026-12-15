# -*- coding: utf-8 -*-
"""voicecore —— 语音启动器的核心逻辑包。

分层（依赖大致单向向下）：

    config       路径/环境/配置加载/normalize/fill      ← 唯一导出 BASE_DIR
    text         纯文本工具（前缀、繁简、同音字、幻觉检测）
    safety       急停标志 _ABORT / 心跳 HEARTBEAT / 句柄单例
    actions      所有 act_* 动作 + 启动/窗口/进程工具 + 音量状态
    matching     四层匹配算法 + 索引 + 本地 AI 兜底
    capabilities 能力表 ScalarLevel / Capability / CAPS / EXECUTORS
    router       路由 RouteResult / route() / route_verbose()
    audio        麦克风 / 录音 / 识别 / 提示音

launcher.py 只是薄入口：兼容导出 → 守护循环 → main()/CLI。
外部老代码 `import launcher as L; L.route(...)` 仍然可用。
"""

__all__ = [
    "config", "text", "safety", "actions", "matching",
    "capabilities", "router", "audio", "engine",
]
