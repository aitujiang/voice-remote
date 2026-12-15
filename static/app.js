/* ============================================================
   语音助手 · 桌面 UI 逻辑
   ------------------------------------------------------------
   纯原生 JS，无框架。

   认证：页面通过 Cookie lan_token 认证（和手机页面同一套）。
         pywebview 里由后端注入 ?t=；浏览器里首次访问会走登录页。
   ============================================================ */

(function () {
  "use strict";

  // ---------------------------------------------------------- 常量

  const API = {
    state:     "/api/ui/state",
    settings:  "/api/ui/settings",
    history:   "/api/ui/history",
    logs:      "/api/ui/logs",
    apps:      "/api/ui/apps",
    playbooks: "/api/ui/playbooks",
    text:      "/api/text",
    call:      "/api/call",
  };

  // ---------------------------------------------------------- 后端地址
  //
  // 页面可能由两种源头提供：
  //   ① lan_voice 自己（https://<局域网IP>:8765/ui/）→ 同源，直接用相对路径
  //   ② pywebview 的本地静态服务（http://127.0.0.1:<随机端口>/）
  //      → 和 lan_voice 不同源，必须用绝对地址 http(s)://127.0.0.1:8765
  //
  // ?lan= 参数可覆盖（调试用）；否则由 pywebview 的 Bridge 注入。
  let LAN_BASE = "";

  function resolveLanBase() {
    const q = new URLSearchParams(location.search).get("lan");
    if (q) return q.replace(/\/+$/, "");

    // 端口 8765 说明就是 lan_voice 本体，用相对路径
    if (location.port === "8765") return "";

    // 否则假定桌面窗口。桌面窗口在 WebView2 里跑，它不信任自签证书，
    // 所以不能用 https://127.0.0.1:8765 —— 改用 lan_voice 额外开的纯 HTTP 端口（8769）。
    return "http://127.0.0.1:8769";
  }

  function apiUrl(path) {
    return LAN_BASE + path;
  }

  const POLL_MS = 2000;        // state 轮询间隔（WebSocket 断线时的兜底）
  const LOG_MAX_LINES = 200;

  // ---------------------------------------------------------- 状态

  const S = {
    ws: null,
    wsReady: false,
    wsPort: 0,          // 由 /api/ui/state 下发（wss 端口）
    wsPlainPort: 0,     // 明文 ws 端口（桌面窗口用）
    token: "",          // 由 /api/ui/state 下发（pywebview 环境下没有 URL 参数时用）
    recording: false,
    mediaStream: null,
    audioCtx: null,
    buffers: [],
    sampleRate: 48000,
    stateTimer: null,
    volumeDragging: false,
    lastVolumeFromServer: null,
  };

  // ---------------------------------------------------------- DOM

  const $ = (id) => document.getElementById(id);
  const el = {};

  function cacheDom() {
    el.dot        = $("statusDot");
    el.statusText = $("statusText");
    el.uptime     = $("uptimeText");
    el.model      = $("statModel");
    el.volume     = $("statVolume");
    el.count      = $("statCount");
    el.apps       = $("statApps");
    el.talkBtn    = $("talkBtn");
    el.levelFill  = $("levelFill");
    el.talkHint   = $("talkHint");
    el.textInput  = $("textInput");
    el.sendBtn    = $("sendBtn");
    el.slider     = $("volumeSlider");
    el.sliderVal  = $("volumeValue");
    el.stopBtn    = $("stopBtn");
    el.logBox     = $("logBox");
  }

  // ---------------------------------------------------------- 工具

  function nowTime() {
    return new Date().toLocaleTimeString("zh-CN", { hour12: false });
  }

  function log(cls, text) {
    if (!el.logBox) return;
    const line = document.createElement("div");
    line.className = "log-line " + (cls || "info");
    const t = document.createElement("span");
    t.className = "log-time";
    t.textContent = nowTime();
    const m = document.createElement("span");
    m.className = "log-text";
    m.textContent = text;
    line.appendChild(t);
    line.appendChild(m);
    el.logBox.appendChild(line);

    // 限制行数，避免长跑把内存吃掉
    while (el.logBox.childElementCount > LOG_MAX_LINES) {
      el.logBox.removeChild(el.logBox.firstChild);
    }
    el.logBox.scrollTop = el.logBox.scrollHeight;
  }

  function setStatus(kind, text) {
    if (el.dot) el.dot.className = "status-dot " + (kind || "");
    if (el.statusText && text) el.statusText.textContent = text;
  }

  function fmtUptime(sec) {
    if (typeof sec !== "number" || sec < 0) return "";
    const s = Math.floor(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const ss = s % 60;
    if (h > 0) return "已运行 " + h + "h " + m + "m";
    if (m > 0) return "已运行 " + m + "m " + ss + "s";
    return "已运行 " + ss + "s";
  }

  // ---------------------------------------------------------- HTTP

  async function apiGet(path) {
    const r = await fetch(apiUrl(path), { credentials: "include" });
    if (!r.ok) {
      if (r.status === 401) {
        const e = new Error("未登录");
        e.status = 401;
        throw e;
      }
      throw new Error("HTTP " + r.status);
    }
    const j = await r.json();
    return j;
  }

  async function apiPost(path, payload) {
    const r = await fetch(apiUrl(path), {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
    const j = await r.json().catch(function () { return null; });
    if (r.status === 401) {
      const e = new Error("未登录");
      e.status = 401;
      throw e;
    }
    return { status: r.status, body: j };
  }

  // ---------------------------------------------------------- 状态刷新

  async function refreshState() {
    try {
      const j = await apiGet(API.state);
      if (!j || !j.ok) return;
      applyState(j.value || {});
    } catch (e) {
      if (e && e.status === 401) {
        setStatus("err", "未登录");
        log("err", "未登录：请用带口令的地址重新打开");
        return;
      }
      setStatus("err", "连接失败");
    }
  }

  function applyState(st) {
    // WebSocket 端口由后端下发（HTTP 8765 / WS 8766 不同端口）
    if (typeof st.ws_plain_port === "number" && st.ws_plain_port > 0) {
      S.wsPlainPort = st.ws_plain_port;
    }
    if (typeof st.ws_port === "number" && st.ws_port > 0 && st.ws_port !== S.wsPort) {
      S.wsPort = st.ws_port;
      // 第一次拿到端口时连 WS（之前连不上是端口错了）
      if (!S.ws) connectWs();
    }
    if (typeof st.token === "string" && st.token) S.token = st.token;

    if (typeof st.model === "string" && st.model) {
      el.model.textContent = st.model;
      el.model.title = st.model;
    } else {
      el.model.textContent = "默认模型";
    }

    if (typeof st.volume === "number") {
      el.volume.textContent = st.volume;
      // 用户正在拖滑块时不要抢他的值
      if (!S.volumeDragging) {
        el.slider.value = st.volume;
        el.sliderVal.textContent = st.volume;
      }
    } else {
      el.volume.textContent = "—";
    }

    if (typeof st.count === "number") el.count.textContent = st.count;

    if (typeof st.apps === "number") {
      const pb = typeof st.playbooks === "number" ? st.playbooks : 0;
      el.apps.textContent = st.apps + " / " + pb;
    }

    el.uptime.textContent = fmtUptime(st.uptime);

    if (!S.recording) {
      setStatus("ok", st.dry ? "运行中（干跑模式）" : "运行中");
    }
  }

  // ---------------------------------------------------------- WebSocket（录音）

  // WebSocket 端口和 HTTP 端口不同（HTTP 8765 / WS 8766），
  // 所以不能用 location.host 直接拼 —— 那样会连到 8765:/ws，必然失败
  // （曾导致页面日志一直刷「WebSocket 断开，3 秒后重连」）。
  // 端口由 /api/ui/state 的 ws_port 下发，拿不到时退回「HTTP 端口 + 1」。
  function wsBase() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const host = location.hostname;
    // 桌面窗口（WebView2）不信任自签证书，必须用明文 ws 端口；
    // 浏览器打开 https:// 时才用 wss 端口。
    let port = (proto === "ws:") ? (S.wsPlainPort || S.wsPort) : S.wsPort;
    if (!port) {
      const cur = location.port ? parseInt(location.port, 10)
                                : (proto === "wss:" ? 443 : 80);
      port = cur + 1;
    }
    return proto + "//" + host + ":" + port;
  }

  function wsToken() {
    // 优先 URL 参数；pywebview 或记住 Cookie 后可能没有 URL 参数
    return new URLSearchParams(location.search).get("t") || S.token || "";
  }

  function connectWs() {
    const base = wsBase();
    const token = wsToken();
    let url = base + "/ws";
    if (token) url += "?t=" + encodeURIComponent(token);

    try {
      S.ws = new WebSocket(url);
    } catch (e) {
      log("err", "WebSocket 创建失败：" + e.message);
      return;
    }

    S.ws.binaryType = "arraybuffer";

    S.ws.onopen = function () {
      S.wsReady = true;
      log("ok", "已连接服务端");
      initMic();
    };

    S.ws.onclose = function () {
      S.wsReady = false;
      S.recording = false;
      el.talkBtn.disabled = true;
      el.talkBtn.textContent = "连接中…";
      el.talkBtn.classList.remove("recording");
      log("err", "WebSocket 断开，3 秒后重连");
      setTimeout(connectWs, 3000);
    };

    S.ws.onerror = function () {
      log("err", "WebSocket 错误");
    };

    S.ws.onmessage = function (ev) {
      if (typeof ev.data !== "string") return;
      let m;
      try { m = JSON.parse(ev.data); } catch (_) { return; }

      if (m.type === "result") {
        log(m.ok ? "ok" : "err",
            (m.ok ? "✓ " : "✗ ") + (m.text || "") + (m.message ? " — " + m.message : ""));
        refreshState();
      } else if (m.type === "hello") {
        log("info", "服务端就绪");
      } else if (m.type === "auth_failed") {
        setStatus("err", "鉴权失败");
        log("err", m.message || "鉴权失败");
      }
    };
  }

  // ---------------------------------------------------------- 麦克风

  async function initMic() {
    try {
      S.mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      S.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      S.sampleRate = S.audioCtx.sampleRate;

      const src = S.audioCtx.createMediaStreamSource(S.mediaStream);
      const proc = S.audioCtx.createScriptProcessor(4096, 1, 1);

      proc.onaudioprocess = function (ev) {
        const inp = ev.inputBuffer.getChannelData(0);

        // 电平显示
        let sum = 0;
        for (let i = 0; i < inp.length; i++) sum += inp[i] * inp[i];
        const rms = Math.sqrt(sum / inp.length);
        el.levelFill.style.width = Math.min(100, rms * 800) + "%";

        if (S.recording) {
          const c = new Int16Array(inp.length);
          for (let i = 0; i < inp.length; i++) {
            const v = Math.max(-1, Math.min(1, inp[i]));
            c[i] = v < 0 ? v * 0x8000 : v * 0x7FFF;
          }
          S.buffers.push(c);
        }
      };

      src.connect(proc);
      proc.connect(S.audioCtx.destination);
      S._src = src;
      S._proc = proc;

      el.talkBtn.disabled = false;
      el.talkBtn.textContent = "按住说话";
      el.talkHint.textContent = "按住按钮说话，松开自动识别";
      el.talkHint.className = "hint";
      log("ok", "麦克风就绪 " + S.sampleRate + "Hz");
    } catch (e) {
      el.talkBtn.disabled = true;
      el.talkBtn.textContent = "无麦克风";
      el.talkHint.textContent = "麦克风不可用：" + (e.message || e);
      el.talkHint.className = "hint err";
      log("err", "麦克风不可用：" + (e.message || e));
    }
  }

  function startRecording() {
    if (!S.wsReady || S.recording) return;
    S.recording = true;
    S.buffers = [];
    el.talkBtn.classList.add("recording");
    el.talkBtn.textContent = "松开结束";
    setStatus("busy", "正在录音…");
    el.talkHint.textContent = "正在录音…";

    try {
      S.ws.send(JSON.stringify({ type: "start", sr: S.sampleRate }));
    } catch (e) {
      log("err", "发送 start 失败：" + e.message);
      stopRecording(true);
    }
  }

  function stopRecording(abort) {
    if (!S.recording) return;
    S.recording = false;
    el.talkBtn.classList.remove("recording");
    el.talkBtn.textContent = "按住说话";

    if (abort) {
      S.buffers = [];
      setStatus("ok", "运行中");
      return;
    }

    // 把所有 Int16 块拼成一个 ArrayBuffer 发过去
    const total = S.buffers.reduce(function (n, b) { return n + b.length; }, 0);
    if (total === 0) {
      el.talkHint.textContent = "没录到声音";
      setStatus("ok", "运行中");
      try { S.ws.send(JSON.stringify({ type: "end" })); } catch (_) {}
      return;
    }

    const merged = new Int16Array(total);
    let off = 0;
    for (let i = 0; i < S.buffers.length; i++) {
      merged.set(S.buffers[i], off);
      off += S.buffers[i].length;
    }
    S.buffers = [];

    try {
      S.ws.send(merged.buffer);
      S.ws.send(JSON.stringify({ type: "end" }));
      el.talkHint.textContent = "识别中…";
      setStatus("busy", "识别中…");
    } catch (e) {
      log("err", "发送音频失败：" + e.message);
      setStatus("ok", "运行中");
    }
  }

  // ---------------------------------------------------------- 文字指令

  async function sendText() {
    const text = (el.textInput.value || "").trim();
    if (!text) return;

    setStatus("busy", "处理中…");
    log("info", "→ " + text);
    el.sendBtn.disabled = true;

    try {
      const r = await apiPost(API.text, { text: text });
      const b = r.body || {};
      const ok = r.status === 200 && b.ok;
      const msg = ok ? (b.value || "完成") : (b.error || "失败");
      log(ok ? "ok" : "err", (ok ? "✓ " : "✗ ") + msg);
      if (ok) el.textInput.value = "";
    } catch (e) {
      log("err", "请求失败：" + e.message);
    } finally {
      el.sendBtn.disabled = false;
      setStatus("ok", "运行中");
      el.textInput.focus();
    }
  }

  // ---------------------------------------------------------- 音量

  let volumeTimer = null;

  function onVolumeInput() {
    S.volumeDragging = true;
    el.sliderVal.textContent = el.slider.value;
  }

  function onVolumeChange() {
    const v = parseInt(el.slider.value, 10) || 0;
    S.volumeDragging = false;

    // 防抖：拖动结束时才真正下发，避免拖动过程中刷屏
    if (volumeTimer) clearTimeout(volumeTimer);
    volumeTimer = setTimeout(async function () {
      log("info", "设置音量 → " + v);
      try {
        const r = await apiPost(API.call, {
          action: "set_volume",
          args: { value: v },
        });
        const b = r.body || {};
        if (r.status === 200 && b.ok) {
          log("ok", "音量已设为 " + v);
        } else {
          log("err", "音量设置失败：" + (b.error || ("HTTP " + r.status)));
        }
      } catch (e) {
        log("err", "音量请求失败：" + e.message);
      }
      refreshState();
    }, 120);
  }

  // ---------------------------------------------------------- 急停

  async function doStop() {
    log("warn", "⚠ 触发急停");
    setStatus("busy", "正在停止…");
    // 立刻中断本地录音
    stopRecording(true);
    try {
      const r = await apiPost(API.call, { action: "stop", args: {} });
      const b = r.body || {};
      if (r.status === 200 && b.ok) {
        log("ok", "已停止：" + (b.value || "全部取消"));
        setStatus("ok", "运行中");
      } else {
        log("err", "停止失败：" + (b.error || ("HTTP " + r.status)));
        setStatus("err", "停止失败");
      }
    } catch (e) {
      log("err", "停止请求失败：" + e.message);
      setStatus("err", "停止失败");
    }
    refreshState();
  }

  // ---------------------------------------------------------- Tab 切换

  function initTabs() {
    const tabs = document.querySelectorAll(".tab");
    tabs.forEach(function (t) {
      t.addEventListener("click", function () {
        tabs.forEach(function (x) { x.classList.remove("active"); });
        t.classList.add("active");
        const name = t.dataset.tab;
        document.querySelectorAll(".panel").forEach(function (p) {
          p.classList.toggle("active", p.id === "panel-" + name);
        });
      });
    });
  }

  // ---------------------------------------------------------- 初始化

  function initEvents() {
    // 按住说话：鼠标 + 触摸都支持
    const b = el.talkBtn;
    b.addEventListener("mousedown", function (e) { e.preventDefault(); startRecording(); });
    b.addEventListener("mouseup", function (e) { e.preventDefault(); stopRecording(false); });
    b.addEventListener("mouseleave", function () {
      // 鼠标拖出按钮 = 放弃这次录音，避免「按了没松」卡死
      if (S.recording) stopRecording(true);
    });
    b.addEventListener("touchstart", function (e) { e.preventDefault(); startRecording(); }, { passive: false });
    b.addEventListener("touchend", function (e) { e.preventDefault(); stopRecording(false); }, { passive: false });
    b.addEventListener("touchcancel", function () { stopRecording(true); });

    // 全局松手兜底：鼠标在按钮外松开也要结束录音
    document.addEventListener("mouseup", function () {
      if (S.recording) stopRecording(false);
    });

    // 文字
    el.sendBtn.addEventListener("click", sendText);
    el.textInput.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); sendText(); }
    });

    // 音量
    el.slider.addEventListener("input", onVolumeInput);
    el.slider.addEventListener("change", onVolumeChange);

    // 急停
    el.stopBtn.addEventListener("click", doStop);

    // 回到窗口时刷新一次（避免后台挂太久状态过期）
    window.addEventListener("focus", refreshState);
  }

  async function initBridge() {
    // pywebview 会在 document 之后注入 window.pywebview
    if (!window.pywebview || !window.pywebview.api) return;
    try {
      const base = await window.pywebview.api.get_lan_base();
      if (base) {
        LAN_BASE = String(base).replace(/\/+$/, "");
        log("info", "桌面窗口模式，后端：" + LAN_BASE);
      }
    } catch (e) {
      log("warn", "读取桌面桥接失败：" + (e && e.message ? e.message : e));
    }
  }

  function init() {
    cacheDom();
    initTabs();
    initEvents();

    LAN_BASE = resolveLanBase();
    log("info", "界面已加载");

    // 有 pywebview 桥接就先问一次真实后端地址，再连
    initBridge().then(function () {
      // 先拉一次状态拿到 ws_port，再连 WebSocket（避免用错端口）
  refreshState().then(function () {
    if (!S.ws) connectWs();     // state 没下发端口时的兜底
  });
      refreshState();
      S.stateTimer = setInterval(refreshState, POLL_MS);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
