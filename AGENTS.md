# 工作区约定（dshworkingaiagentui）

语音遥控 / 语音启动器项目。Windows，Python（`.venv`），本地离线语音识别 + PC 控制 + 局域网遥控。

---

## 一、**做任何 UI 之前，先读 `UI-STYLE.md`**

**本项目所有界面（网页、桌面窗口、手机页、报表、文档配图）统一使用「终末地 / endfield-ui」风格。**

```
UI-STYLE.md          ← 强制规范（变体卡、硬禁令、切角语义、token 真值、部件清单、状态机、文案规则、自检清单）
web/                 ← 已落地的界面
dsh-endfield-ui/     ← 设计过程与样张
```

**三条最容易被违反、也最致命的：**

1. **无圆角、无阴影、无渐变、只有一个强调色（黄 `#FFFA00`）**
2. **切角只给「可按」的元素**（按钮/快捷块/编号标签/筛选块/标签栏当前格）；结果条、输入框、列表行、面板一律直角
3. **界面上的每个数字都必须能追溯到真实数据源**（`apps.json` / `playbooks.json` / `voicecore.capabilities` / `lan_voice.py` 接口），禁止编造耗时或假技术文字

改完 UI 过一遍 `UI-STYLE.md` §9 的 12 条自检。

---

## 二、代码结构

```
launcher.py          入口（CLI / 语音循环 / 守护 / --ui / --text）       ~780 行
lan_voice.py         HTTP(8765/8769) + WS(8766/8770) + ESP32(8767) + 页面路由
engine.py            UIA 自动化引擎
indexer.py           全机索引

voicecore/           业务层（19 模块）
  config / text / matching / router / capabilities / actions / audio
  safety / result / log / typing_ext / api / events / event_bus
  homeassistant / triggers / esp_bridge / ui / settings

web/                 终末地风格前端（remote / console / login + assets）
static/              上一代简化 UI（/ui，保留兼容）
```

**UI 只通过 HTTP/WS 与业务层通信，不直接 import `voicecore`。**

---

## 三、跑起来

```powershell
# 启动服务（8765 HTTPS + 8766 WS + 8767 ESP32 + 8769/8770 桌面窗口明文）
cd D:\dshworkingaiagentui
.venv\Scripts\python.exe lan_voice.py

# 桌面窗口（pywebview）
.venv\Scripts\python.exe launcher.py --ui

# 单次文字指令
.venv\Scripts\python.exe launcher.py --text "打开记事本"
```

**访问口令**：`_lan_token.txt`（默认 `voice`）

---

## 四、测试（改完必须全过）

```powershell
$py='D:\dshworkingaiagentui\.venv\Scripts\python.exe'
$env:PYTHONIOENCODING='utf-8'
& $py run_all_tests.py          # 14 套 1905 项，约 18 秒
```

**单套**：`& $py _test_route.py`、`_test_search.py`、`_test_capability.py`、`_test_api.py`、`_test_events.py`、`_test_ha.py`、`_test_asr.py`、`_test_safety.py`、`_test_log.py`、`_test_result.py`、`_test_settings.py`、`_test_triggers.py`、`_test_capfix.py`、`_test_state_race.py`

**控制台输出格式被测试锁死**：改 `launcher.py` 的输出必须保持逐字一致（有 6 条 CLI 金标准对拍）。

---

## 五、几个踩过的坑（别再踩）

| 坑 | 结论 |
|---|---|
| **PowerShell 写文件带 BOM** | 读配置一律 `encoding="utf-8-sig"`；写一律 `encoding="utf-8"` 且不加 BOM |
| **WebView2 不信任自签证书** | 桌面窗口必须走明文端口（8769/8770），不能用 8765/8766 |
| **浏览器麦克风要 HTTPS** | 手机页面不能改回 http |
| **`b"中文"` 是语法错误** | 用 `"中文".encode("utf-8")` |
| **`_test_*.py` 不要改** | 它们是行为金标准；改实现不改测试 |
| **COM 未按线程初始化** | 多线程 HTTP handler 里调 COM（音量/ShellExecute）前必须 `CoInitialize`，否则进程会原生 abort |

---

## 六、命名与风格

- 中文注释优先（这个项目的读者是中文母语）
- 变量/函数英文，注释解释「为什么」而不是「做什么」
- 新增能力走 `Capability` + `EXECUTORS` 注册，不改解析器
- 新增平台只改 `apps.json`，不改代码
- 危险操作（删除/关机/门锁）必须 `require_confirm`
