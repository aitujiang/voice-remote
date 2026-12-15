# 语音遥控 · voice-remote

> 说一句话，电脑替你动手。本地离线语音识别 + PC 控制 + 局域网手机遥控。

Windows 上的语音启动器：按住 `F9` 说话，松开后离线识别、本地路由、执行——打开应用、搜视频、调音量、跑剧本、开文件。手机打开网页也能按住说话操控电脑。**不接任何云端 API，全程本机运行。**

界面采用「终末地」风格（纸白 + 墨 + 单一酸黄、切角只给可按元素、细线分区），设计规则见 [`UI-STYLE.md`](UI-STYLE.md)。

---

## 功能

### 语音控制
- **离线识别**：faster-whisper `small` 模型，`temperature=0`、VAD 关闭，纯本机
- **同音字纠错**：15 条纠正表（如「希沃白版」→「希沃白板」）
- **两种说法**：本机麦克风（`F9` 按住说话）或手机遥控（局域网）
- **文字指令**：也可打字发送（`/api/text`）

### 六层路由（命中即停）
| 层 | 作用 | 例子 |
|---|---|---|
| 用户规则 · 最前 | 你自定义的「说什么 → 做什么」 | 说「剪视频」→ 打开剪映 |
| 1.3 准 API 搜索 | 直接打开搜索结果页 | 「搜B站 周杰伦」 |
| 1.25 能力 | 标量能力（音量等） | 「音量调大」「调到 70」 |
| 1 应用匹配 | 25 个应用（14 网页 / 9 程序 / 2 系统入口） | 「打开记事本」「看B站」 |
| 1.5 剧本 | 12 个剧本（10 单步 / 2 多步） | 「截图」「保存」「写字」 |
| 1.7 全机索引 | 应用 + 文件夹 + 文件（见下） | 「打开 1.20备份」 |
| 2 本地 AI | Ollama 兜底（可选，未装则跳过） | 复杂句式 |
| 用户规则 · 最后 | 兜底规则 | — |

### 文件搜索（三档）
- **常用**（默认）：图片 / 视频 / 音频 / 文档 / 文件夹 / 应用
- **少数**（按住 `F10` 说话）：额外 `.py .js .html .apk .zip` 等源码、安装包、压缩包
- **完全**：全盘扫描（跳过系统目录），深度 3
- **最近使用**优先：同分时 `最近 > 钉住 > 常用目录 > 其他盘`
- **中文数字归一化**（「二零二四」→ 2024）、**缩写 / 分词匹配**（`vsc` → Visual Studio Code）
- 索引自动生成：`python indexer.py`；配置在设置页「文件搜索」里改

### 自定义规则
在设置页里写「说什么 → 做什么」，一条规则可含**多个动作**（按勾选顺序执行）：
- **9 类动作**：打开网页 / 启动程序 / 打开文件夹 / 打开文件 / 在网站上搜索 / 调能力 / 按键 / 输入文字 / 运行剧本
- **4 种匹配**：包含任意 / 全部包含 / 正则（捕获组 `{1}`）/ 前缀
- **占位符**：`{1} {2}` `{rest}` `{text}`
- **条件**：星期、小时
- 优先级：最前 / 最后

### 三个界面
- **手机遥控**（`/`）：遥控（按住说话 + 电平条 + 结果条）、记录、设备、设置
- **桌面控制台**（`/console`）：概览看板 + 圆盘 + 指令 / 应用 / 通道 / 设置 四区
- **登录页**（`/login`）：口令认证

### 服务端口
| 端口 | 用途 |
|---|---|
| 8765 HTTPS | 浏览器 / 手机页面 |
| 8766 WSS | 浏览器音频流 |
| 8767 HTTP | ESP32 单片机桥（可选） |
| 8769 HTTP | 桌面窗口 API（仅 127.0.0.1） |
| 8770 WS | 桌面窗口音频（仅 127.0.0.1） |

---

## 快速开始

### 环境
- Windows 10/11
- Python 3.12+
- 麦克风（用语音功能时）

### 安装
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 首次运行
```powershell
python launcher.py --check        # 检查配置
python launcher.py --text "打开记事本"   # 文字指令试一句
python indexer.py                 # 建立索引（应用/文件夹/文件）
python lan_voice.py               # 启动 Web 服务
```

首次启动语音会下载 faster-whisper 的 `small` 模型到 `models/`（约 1GB，不进仓库）。

### 打开界面
```
手机端    https://<本机IP>:8765/?t=voice
桌面控制台 https://<本机IP>:8765/console?t=voice
登录页    https://<本机IP>:8765/login
```
首次打开会提示自签证书 → 继续访问即可。默认口令见 `_lan_token.txt`（首次运行生成，默认 `voice`；`127.0.0.1` 免认证）。

### 常用命令
```powershell
python launcher.py --voice      # 语音模式（F9 按住说话）
python launcher.py --ui         # 桌面窗口（pywebview）
python launcher.py --text "..."  # 单次文字指令
python launcher.py --dry "..."   # 只路由不执行
python launcher.py --list        # 列出应用/剧本
python launcher.py --both        # 语音 + Web 一起
```

### 热键
| 键 | 作用 |
|---|---|
| `F9` 按住 | 说话（松开结束） |
| `F10` 按住（同时） | 少数模式（额外搜源码/安装包/压缩包等） |
| `F12` | 退出 |

---

## 目录结构
```
voice-remote/
├─ launcher.py        入口（CLI / 语音循环 / 守护 / --ui / --text）
├─ lan_voice.py       HTTP + WS 服务与页面路由（8765/8766/8767/8769/8770）
├─ engine.py          UIA 自动化引擎
├─ indexer.py         应用 / 文件夹 / 文件索引
├─ run_all_tests.py   测试总入口（17 套 / 2100+ 断言）
├─ voicecore/         业务层 24 模块
│   ├─ config / text / matching / router
│   ├─ capabilities / actions / safety / result
│   ├─ audio / triggers / minor_mode / fileindex
│   ├─ api / events / event_bus / homeassistant / esp_bridge
│   ├─ rules / settings / log / typing_ext / ui
│   └─ print_to_log
├─ web/               终末地风格前端（remote / console / login + assets）
├─ static/            旧版简化 UI（/ui 兼容）
├─ apps.json          应用配置（加软件只改这里）
├─ playbooks.json     剧本配置（action 说明写在文件内 _说明 字段）
├─ routes.json        用户规则（网页里增删）
└─ _test_*.py         17 套回归测试
```

**UI 只通过 HTTP/WS 与业务层通信，不直接 import `voicecore`。**

---

## 配置

| 文件 | 说明 | 是否进仓库 |
|---|---|---|
| `apps.json` | 应用 / 搜索平台 / 别名 | ✅ |
| `playbooks.json` | 剧本（触发词 + 步骤），`_说明` 字段带完整动作说明 | ✅ |
| `routes.json` | 用户规则（默认空表） | ✅（空表） |
| `files_config.json` | 文件搜索模式 / 目录 / 钉住（自动生成） | ❌ 运行时 |
| `index.json` | 索引（`python indexer.py` 生成，含本机路径） | ❌ 运行时 |
| `_lan_token.txt` | 访问口令（首次生成） | ❌ 敏感 |
| `runtime_settings.json` | 设置页改动的持久化 | ❌ 运行时 |

**加新软件只改 `apps.json`，写新剧本只改 `playbooks.json`，不需要动代码。**

---

## 测试
```powershell
python run_all_tests.py
```
17 套 / 2100+ 项断言（路由、搜索、能力、规则、文件索引、事件、状态竞态、安全、日志等），约 18 秒。

---

## 设计规范
界面遵循 [`UI-STYLE.md`](UI-STYLE.md)：
- 无圆角、无阴影、无渐变，只有一个强调色（黄 `#FFFA00`）
- **切角只给可点元素**（按钮 / 快捷块 / 编号标签 / 筛选块 / 标签栏当前格）
- 每个数字必须可溯源，不编造耗时
- 界面文案规则、状态机、可访问性底线

---

## 已知限制
- 本地 AI（Tier 2）需要自备 Ollama / llama.cpp，未装则跳过
- 灯 / 门锁 / 郊狼能力只占位，未接执行器
- 无多轮上下文（「再大一点」不记上一句）
- ESP32 桥为可选功能，需另配硬件

---

## License
[MIT](LICENSE)
