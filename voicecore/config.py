# -*- coding: utf-8 -*-
"""voicecore.config —— 路径常量、环境读取、配置加载、normalize / fill
整个包的入口模块：BASE_DIR 按本文件位置算，指向项目根目录
（apps.json / playbooks.json / index.json 都在那里）。"""

import os
import json

try:
    import engine
except Exception:
    engine = None

# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
# （本模块无需额外 import）
# ================================================================ 路径

# 注意：BASE_DIR 必须是**项目根目录**（launcher.py 所在处），
# 因为 apps.json / playbooks.json / index.json 都在那里，
# 而本文件在 voicecore/ 子目录里，所以要往上退一级。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "apps.json")
PLAYBOOK_PATH = os.path.join(BASE_DIR, "playbooks.json")



def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_apps(path=CONFIG_PATH):
    raw = load_json(path)
    return {k: v for k, v in raw.items()
            if not k.startswith("_") and isinstance(v, dict) and "launch" in v}


def load_playbooks(path=PLAYBOOK_PATH):
    if not os.path.isfile(path):
        return {}
    raw = load_json(path)
    return {k: v for k, v in raw.items()
            if not k.startswith("_") and isinstance(v, dict) and "steps" in v}


def get_env():
    try:
        return load_json(CONFIG_PATH).get("_环境", {})
    except Exception:
        return {}


def get_edge_exe():
    return get_env().get("edge_exe") or \
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


# ================================================================ 文本工具

def normalize(text):
    drop = " \t\r\n，。！？、.!?~·-—「」【】()（）\"'“”‘’"
    return "".join(ch for ch in text if ch not in drop).lower()


def fill(value, params):
    if not isinstance(value, str):
        return value
    out = value
    for k, v in params.items():
        out = out.replace("{" + k + "}", str(v))
    return out
