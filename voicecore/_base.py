# -*- coding: utf-8 -*-
"""voicecore._base —— 各模块共用的底层共享状态。

所有源文件都从 **同一个真实模块**（config.py）取 BASE_DIR / engine，
这里只是做一个稳定的转出口，避免每个模块都 import config 造成名字歧义。

    BASE_DIR      项目根目录（绝对路径，指向 launcher.py 所在目录）
    engine        UIA 引擎模块（import 失败时为 None）
    CONFIG_PATH   apps.json 路径
    PLAYBOOK_PATH playbooks.json 路径
    INDEX_PATH    index.json 路径
"""
import os

from voicecore.config import engine               # noqa: F401
from voicecore.config import (BASE_DIR, CONFIG_PATH, PLAYBOOK_PATH)
