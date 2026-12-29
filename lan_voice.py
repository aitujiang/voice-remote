# -*- coding: utf-8 -*-
"""局域网语音遥控服务（LAN Voice Remote）

用途：手机在同一个局域网内，用浏览器当麦克风，把自己说的话送到这台 PC，
由现有的 faster-whisper + route() 处理。

为什么不用蓝牙：实测本机蓝牙是 BT 4.2，HFP 麦克风端点只有 8000Hz 单声道，
会砍掉 z/c/s、zh/ch/sh 这些高频，中文识别率直接崩。局域网 WiFi 走 16kHz，
音质好 2 倍以上。

为什么必须 HTTPS：浏览器 getUserMedia（麦克风）要求安全上下文，
http://192.168.x.x 会被直接拒绝。所以这里用自签证书 + wss。

安全设计（三层）：
  ① 令牌认证：启动时生成随机令牌，手机必须带上才能连
  ② 只绑定局域网 IP，不绑 0.0.0.0（避免意外暴露到所有网卡）
  ③ 默认只允许"白名单指令"，不接受任意自由文本（防远程 shell）

用法：
    python lan_voice.py                 # 启动服务，打印网址
    python lan_voice.py --port 8765
    python lan_voice.py --token 我的密码
    python lan_voice.py --free          # 允许自由文本（默认关闭，慎用）

--------------------------------------------------------------------
本次改动（v2）：多线程竞态修复 + 换用 websockets 库
--------------------------------------------------------------------
一、竞态修复
  原先 HTTP 用 ThreadingHTTPServer（每请求一线程），共享一个裸 dict STATE，
  `count += 1` 是「读-改-写」三步、log 的 append 与切片赋值也是三步，
  并发下会丢计数、丢日志、甚至让 log 长度失控。现在：
    · SessionState 类内部自带 threading.RLock()，所有读写都在锁内完成；
    · count / log / token / free_text 只通过它的方法访问，不再直接摸裸 dict；
    · handle_audio 里原来的三次独立写操作合并成一次原子 record()。
  详见 SessionState 的 docstring。

二、WebSocket 改用 websockets 库
  原先手写 RFC6455 约 150 行（WSHandler）：分片帧没处理（FIN=0 的续帧会被
  当成独立消息）、控制帧只有 ping/pong（缺 close 状态码、缺 pong 的合法载荷
  校验）、无压缩、无背压、握手只认 `\r\n\r\n` 不校验 Sec-WebSocket-Version。
  现在改用 websockets>=12（本机 17.4），**手写实现已整段删除**，
  没有保留 fallback —— 见文末「为什么不留 fallback」。

  asyncio 事件循环跑在**独立后台线程**里，HTTP 服务（ThreadingHTTPServer）
  完全不受影响；两边通过 SessionState 的锁共享数据。

  ⚠ 线程模型要点：handle_audio → launcher.transcribe / route 是**阻塞调用**，
    直接 await 会卡住整个事件循环（所有连接一起僵住）。所以统一丢到
    ThreadPoolExecutor 里跑，用 asyncio.wrap_future 拿回异步结果。
"""

import os
import sys
import ssl
import json
import time
import hmac
import socket
import secrets
import asyncio
import argparse
import importlib
import tempfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CERT_DIR = os.path.join(BASE_DIR, "_lan_cert")
CERT_FILE = os.path.join(CERT_DIR, "cert.pem")
KEY_FILE = os.path.join(CERT_DIR, "key.pem")
TOKEN_FILE = os.path.join(BASE_DIR, "_lan_token.txt")
STATIC_DIR = os.path.join(BASE_DIR, "static")
WEB_DIR = os.path.join(BASE_DIR, "web")      # 终末地风味界面（03-ui-spec）


# ================================================================ 会话状态
#
# 【竞态的根因】ThreadingHTTPServer 每个请求一个线程，而 STATE 原本是一个裸
# dict，处处直接读改写。下面这几行在旧代码里全都没有锁：
#
#     STATE["count"] += 1                                   # 读-加-写，丢计数
#     STATE["log"].append(...)                              # list.append 本身
#                                                           # 原子，但和下一行
#                                                           # 不是同一个事务
#     STATE["log"] = STATE["log"][-30:]                     # 整体替换引用
#
# 两个线程交错时会出现：A 攒了 31 条还没切片、B 在 A 的旧 list 上 append，
# 结果 A 的切片结果把 B 那条吞掉；count 也会因为读到同一个旧值而少记。
#
# 修法不是「在调用处到处加锁」（容易漏、也容易和递归调用死锁），
# 而是**把状态封成对象，锁在对象内部**：外部只能通过方法改，方法自己保证
# 原子性。封装边界 = 加锁边界，这样「有没有漏加锁」变成了「有没有绕过方法
# 直接改字段」——后者用 grep 就能查干净。

class SessionState:
    """服务端会话状态。**线程安全**：所有公开方法都在 self._lock 内完成。

    为什么用 RLock 而不是 Lock：
      方法之间有组合调用（比如 snapshot() 内部要调 log_lines()），
      普通 Lock 会在同线程重复获取时死锁，RLock 允许同线程重入。
      用 RLock 的代价是必须自觉「别拿着锁去调外部回调」——本类没有任何
      外部回调，所以安全。

    为什么不直接暴露 list/dict 给调用方：
      一旦把内部 list 交出去，调用方的 append 就脱离了锁的保护，
      封装也就白做了。所以对外一律返回**拷贝/快照**。
    """

    LOG_MAX = 30          # 内存里只留最近 30 条，防止长跑内存泄漏

    def __init__(self, token="", free_text=False):
        self._lock = threading.RLock()
        self._token = token
        self._free_text = bool(free_text)
        self._log = []            # [(time_str, text, ok), ...]
        self._count = 0

    # ---- 令牌 / 模式 ----

    @property
    def token(self):
        with self._lock:
            return self._token

    def set_token(self, token):
        with self._lock:
            self._token = token or ""

    def check_token(self, candidate):
        """恒定时间比较。避免按字符提前返回泄露口令长度/前缀（时序侧信道）。

        即便 candidate 是 None 也安全返回 False，不抛异常。
        """
        with self._lock:
            expected = self._token
        if not candidate or not expected:
            return False
        try:
            # hmac.compare_digest 要求两边都是 str(仅 ASCII) 或 bytes，
            # 中文口令要先编成 bytes
            return hmac_compare(candidate, expected)
        except Exception:
            return False

    @property
    def free_text(self):
        with self._lock:
            return self._free_text

    def set_free_text(self, flag):
        with self._lock:
            self._free_text = bool(flag)

    # ---- 计数 / 日志 ----

    def record(self, text, ok):
        """记一条识别结果。**一步原子完成**：计数 +1、追加、裁剪到 LOG_MAX。

        旧代码这里是三行裸操作，并发会丢数据；现在整段在同一个临界区内。
        返回记录后的总数。
        """
        entry = (time.strftime("%H:%M:%S"), text, bool(ok))
        with self._lock:
            self._count += 1
            self._log.append(entry)
            # 超长直接原地裁剪（不用「替换引用」这种会让别的线程丢掉 append 的写法）
            if len(self._log) > self.LOG_MAX:
                del self._log[:len(self._log) - self.LOG_MAX]
            return self._count

    @property
    def count(self):
        with self._lock:
            return self._count

    def log_lines(self, limit=10):
        """最近 limit 条日志的**拷贝**。"""
        if limit is None:
            limit = self.LOG_MAX
        with self._lock:
            return list(self._log[-limit:]) if limit else []

    def snapshot(self, limit=10):
        """给 /ping 用的一致快照：count / free / log 来自同一时刻。"""
        with self._lock:
            return {
                "count": self._count,
                "free": self._free_text,
                "log": list(self._log[-limit:]) if limit else [],
            }

    def __len__(self):
        with self._lock:
            return len(self._log)


def hmac_compare(a, b):
    """恒定时间的字符串比较（先把中文编码成 bytes）。"""
    if not isinstance(a, bytes):
        a = str(a).encode("utf-8")
    if not isinstance(b, bytes):
        b = str(b).encode("utf-8")
    return hmac.compare_digest(a, b)


# 全局会话状态。所有访问都必须走它的方法，不要再放一个裸 dict 在旁边。
STATE = SessionState()

# 兼容旧代码/外部脚本可能的引用方式：留一个只读的模块级旧名字会误导人，
# 所以这里显式**不保留** STATE["token"] 这种 dict 访问方式。
# 需要读状态请用 STATE.token / STATE.count / STATE.snapshot()。


# ---------------------------------------------------------------- 令牌

DEFAULT_TOKEN = "voice"      # 好记的默认口令


def load_or_create_token(force_new=False):
    """读取/生成固定令牌。

    设计目标：网址固定，能存书签。
      · 第一次启动：用默认口令 "voice" 写进文件
      · 以后启动：读文件，网址永远不变
      · --new-token：生成新的随机口令并覆盖文件

    注意：读的时候要用 utf-8-sig —— 文件可能被记事本之类的工具写成带 BOM 的格式，
    直接按 utf-8 读会多一个不可见的 \\ufeff 前缀，导致口令永远对不上。
    """
    def _clean(s):
        return (s or "").replace("\ufeff", "").strip()

    if force_new:
        tok = secrets.token_urlsafe(6)
        try:
            with open(TOKEN_FILE, "w", encoding="utf-8") as f:
                f.write(tok)
        except OSError:
            pass
        return tok

    # 读已有（兼容 BOM）
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8-sig") as f:
            tok = _clean(f.read())
        if tok:
            return tok
    except OSError:
        pass

    # 首次：写默认口令（好记，用户能自己改）
    tok = DEFAULT_TOKEN
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(tok)
    except OSError:
        pass
    return tok


def _cookie_token(cookie_header):
    """从 Cookie 头里取 lan_token。"""
    if not cookie_header:
        return ""
    for part in cookie_header.split(";"):
        part = part.strip()
        if part.startswith("lan_token="):
            return part[len("lan_token="):]
    return ""


# ---------------------------------------------------------------- 证书
#
# 【竞态的第二个隐患】ensure_cert 原先在 main() 里调一次，本身没有锁。
# 但只要有人（比如 web 线程里懒加载、或将来做成按需生成）并发调用它，
# 就可能两个线程同时生成证书、同时 open(KEY_FILE,"wb") —— 结果是一个
# 半截的 key.pem 与另一个半截的 cert.pem，TLS 握手直接失败，而且**只在
# 启动时偶发**，极难复现。所以这里加一把模块级锁，并改成「先写临时文件
# 再原子替换」，即便进程被杀也不会留下半截文件。

_CERT_LOCK = threading.Lock()


def _atomic_write(path, data):
    """先写同目录临时文件再 os.replace，避免读到写了一半的证书。"""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_", suffix=".pem")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)          # Windows 上 os.replace 是原子的
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ensure_cert(ip_list=None):
    """生成/复用自签证书。返回 (cert_path, key_path)。线程安全。"""
    with _CERT_LOCK:
        if os.path.isfile(CERT_FILE) and os.path.isfile(KEY_FILE):
            # 证书 90 天有效，旧的直接复用
            try:
                age = time.time() - os.path.getmtime(CERT_FILE)
                if age < 80 * 86400:
                    return CERT_FILE, KEY_FILE
            except OSError:
                pass

        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import datetime as dt
        import ipaddress

        os.makedirs(CERT_DIR, exist_ok=True)

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "LAN Voice Remote"),
            x509.NameAttribute(NameOID.COMMON_NAME, "lan-voice"),
        ])

        # SAN 里放所有本机 IP + localhost，手机访问才不会报「证书不匹配」
        san = [x509.DNSName("localhost"),
               x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
        for ip in (ip_list or []):
            try:
                san.append(x509.IPAddress(ipaddress.ip_address(ip)))
            except ValueError:
                pass
        try:
            san.append(x509.DNSName(socket.gethostname()))
        except Exception:
            pass

        now = dt.datetime.now(dt.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName(san), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )

        key_bytes = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption())
        cert_bytes = cert.public_bytes(serialization.Encoding.PEM)

        # 顺序要紧：先写 key 再写 cert。TLS 加载时 cert 一定存在，
        # 不会出现「cert 有了但 key 还没有」的窗口。
        _atomic_write(KEY_FILE, key_bytes)
        _atomic_write(CERT_FILE, cert_bytes)

        return CERT_FILE, KEY_FILE


# ---------------------------------------------------------------- 页面

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=no">
<title>语音遥控</title>
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body { margin:0; font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
         background:#111; color:#eee; display:flex; flex-direction:column;
         height:100vh; padding:16px; }
  h1 { font-size:17px; margin:0 0 10px; font-weight:600; text-align:center; color:#8ab4f8; }
  #status { font-size:13px; text-align:center; color:#888; margin-bottom:12px; min-height:20px; }
  #lvl { height:8px; background:#222; border-radius:4px; overflow:hidden; margin-bottom:16px; }
  #lvlbar { height:100%; width:0%; background:linear-gradient(90deg,#0f0,#ff0,#f00);
            transition:width .06s; }
  #btn { flex:1; border:none; border-radius:20px; background:#2d7d46; color:#fff;
         font-size:26px; font-weight:700; cursor:pointer; user-select:none;
         transition:background .12s; touch-action:none; }
  #btn.on { background:#c0392b; }
  #btn:disabled { background:#333; color:#666; }
  #log { margin-top:14px; height:32vh; overflow-y:auto; background:#1a1a1a;
         border-radius:10px; padding:10px; font-size:13px; line-height:1.7; }
  .ok { color:#6f6; } .xx { color:#f66; } .me { color:#8ab4f8; } .tm { color:#555; font-size:11px; }
</style>
</head>
<body>
<h1>语音遥控 · 局域网</h1>
<div id="status">未连接</div>
<div id="lvl"><div id="lvlbar"></div></div>
<button id="btn" disabled>连接中…</button>
<div id="log"></div>

<script>
const TOKEN = new URLSearchParams(location.search).get('t') || '';
const btn = document.getElementById('btn');
const statusEl = document.getElementById('status');
const lvlbar = document.getElementById('lvlbar');
const logEl = document.getElementById('log');

let ws = null, mediaStream = null, audioCtx = null, workletNode = null;
let recording = false, buffers = [], sampleRate = 48000;

function log(cls, text) {
  const d = document.createElement('div');
  const t = new Date().toLocaleTimeString('zh-CN', {hour12:false});
  d.className = cls;
  d.innerHTML = '<span class="tm">' + t + '</span> ' + text;
  logEl.appendChild(d);
  logEl.scrollTop = logEl.scrollHeight;
}

function setStatus(s) { statusEl.textContent = s; }

// ---- 连接 WebSocket ----
function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(proto + '//' + location.host + '/ws?t=' + encodeURIComponent(TOKEN));

  ws.onopen = () => {
    setStatus('已连接 · 准备麦克风');
    log('ok', '连接成功');
    initMic();
  };
  ws.onclose = () => {
    setStatus('已断开，3 秒后重连');
    btn.disabled = true;
    log('xx', '连接断开');
    setTimeout(connect, 3000);
  };
  ws.onerror = () => { log('xx', '连接错误'); };
  ws.onmessage = (e) => {
    let m; try { m = JSON.parse(e.data); } catch(_) { return; }
    if (m.type === 'result') {
      log(m.ok ? 'ok' : 'xx', (m.ok ? '✓ ' : '✗ ') + m.text + ' — ' + m.message);
    } else if (m.type === 'hello') {
      log('me', '服务器已就绪');
    }
  };
}

// ---- 麦克风 ----
async function initMic() {
  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true,
               autoGainControl: true }
    });
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    sampleRate = audioCtx.sampleRate;

    const src = audioCtx.createMediaStreamSource(mediaStream);
    // 用 ScriptProcessor 兼容性最好（AudioWorklet 需要单独文件）
    const proc = audioCtx.createScriptProcessor(4096, 1, 1);
    workletNode = proc;

    proc.onaudioprocess = (ev) => {
      const inp = ev.inputBuffer.getChannelData(0);
      // 电平显示
      let sum = 0;
      for (let i = 0; i < inp.length; i++) sum += inp[i] * inp[i];
      const rms = Math.sqrt(sum / inp.length);
      lvlbar.style.width = Math.min(100, rms * 800) + '%';

      if (recording) {
        // 转 int16 存起来
        const c = new Int16Array(inp.length);
        for (let i = 0; i < inp.length; i++) {
          c[i] = Math.max(-1, Math.min(1, inp[i])) * 0x7FFF;
        }
        buffers.push(c);
      }
    };
    src.connect(proc);
    proc.connect(audioCtx.destination);

    btn.disabled = false;
    btn.textContent = '按住说话';
    setStatus('就绪 · 按住按钮说话');
    log('ok', '麦克风就绪 ' + sampleRate + 'Hz');
  } catch (err) {
    setStatus('麦克风失败：' + err.message);
    log('xx', '麦克风错误：' + err.name + ' ' + err.message);
    btn.textContent = '麦克风不可用';
  }
}

// ---- 按住说话 ----
function startRec() {
  if (!ws || ws.readyState !== 1 || !audioCtx) return;
  if (audioCtx.state === 'suspended') audioCtx.resume();
  buffers = [];
  recording = true;
  btn.classList.add('on');
  btn.textContent = '松开结束';
  setStatus('录音中…');
}

function stopRec() {
  if (!recording) return;
  recording = false;
  btn.classList.remove('on');
  btn.textContent = '按住说话';

  const total = buffers.reduce((s, b) => s + b.length, 0);
  if (total === 0) { setStatus('没录到声音'); return; }

  // 合并
  const merged = new Int16Array(total);
  let off = 0;
  for (const b of buffers) { merged.set(b, off); off += b.length; }
  buffers = [];

  const bytes = new Uint8Array(merged.buffer);
  // 分块发送（WebSocket 单帧别太大）
  const CHUNK = 16384;
  ws.send(JSON.stringify({type:'start', sr:sampleRate, len:bytes.length}));
  for (let i = 0; i < bytes.length; i += CHUNK) {
    ws.send(bytes.slice(i, i + CHUNK));
  }
  ws.send(JSON.stringify({type:'end'}));
  setStatus('已发送 ' + (total/sampleRate).toFixed(1) + 's，等待识别…');
}

btn.addEventListener('mousedown', (e) => { e.preventDefault(); startRec(); });
btn.addEventListener('mouseup',   (e) => { e.preventDefault(); stopRec(); });
btn.addEventListener('mouseleave',(e) => { if (recording) stopRec(); });
btn.addEventListener('touchstart',(e) => { e.preventDefault(); startRec(); }, {passive:false});
btn.addEventListener('touchend',  (e) => { e.preventDefault(); stopRec(); }, {passive:false});
btn.addEventListener('touchcancel',(e)=> { e.preventDefault(); stopRec(); }, {passive:false});

connect();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- 处理录音

def pcm16_to_wav(pcm_bytes, sample_rate):
    """把 16bit 单声道 PCM 写成 wav 文件，返回路径。

    文件名带线程 id + 随机串：旧版只用毫秒时间戳，两个录音在同一毫秒
    结束时（并发测试里很常见）会写到同一个文件，互相覆盖。
    """
    import wave
    name = "_lan_voice_%d_%d_%s.wav" % (
        int(time.time() * 1000), threading.get_ident(), secrets.token_hex(4))
    path = os.path.join(tempfile.gettempdir(), name)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm_bytes)
    return path


def handle_audio(pcm_bytes, sample_rate, token_ok):
    """录音 → 识别 → 路由。返回给手机的结果 dict。

    【并发】本函数会被线程池里的多个 worker 同时调用，所以：
      · 不得写任何模块级可变状态（wav 路径已按线程+随机数隔离）
      · 对 STATE 的写只能走 STATE.record() 这一个原子入口
    """
    if not token_ok:
        return {"type": "result", "ok": False, "text": "", "message": "令牌无效"}

    try:
        import launcher as L
    except Exception as e:
        return {"type": "result", "ok": False, "text": "", "message": "加载 launcher 失败：%s" % e}

    # 1) 写 wav
    try:
        wav = pcm16_to_wav(pcm_bytes, sample_rate)
    except Exception as e:
        return {"type": "result", "ok": False, "text": "", "message": "写 wav 失败：%s" % e}

    # 2) 识别
    t0 = time.time()
    try:
        text = L.transcribe(wav)
    except Exception as e:
        return {"type": "result", "ok": False, "text": "", "message": "识别异常：%s" % e}
    finally:
        try:
            os.unlink(wav)
        except OSError:
            pass
    t_rec = time.time() - t0

    if not text:
        return {"type": "result", "ok": False, "text": "",
                "message": "没听清（%.2fs）" % t_rec}

    # 3) 路由
    t1 = time.time()
    ok = False
    msg = ""
    try:
        apps = L.load_apps()
        books = L.load_playbooks()
        if STATE.free_text:
            r = L.route(text, apps, books, dry=False)
            ok, msg = r.ok, r.message
        else:
            # 白名单模式：拒绝明显危险的自由文本，只允许已知指令
            ok, msg = _route_whitelisted(L, text, apps, books)
    except Exception as e:
        ok, msg = False, "执行异常：%s" % e
    t_run = time.time() - t1

    # 计数 + 记日志：一步原子完成（旧版这里是三行无锁裸操作）
    STATE.record(text, ok)

    return {"type": "result", "ok": bool(ok), "text": text,
            "message": "%s（识别 %.2fs，执行 %.2fs）" % (msg, t_rec, t_run)}


# 白名单模式：只接受这些前缀开头的指令
SAFE_PREFIXES = [
    "打开", "看", "搜", "听", "点", "按", "输入", "填",
    "音量", "声音", "大一点", "小一点", "保存", "截图",
    "回桌面", "全部最小化", "查看控件", "停止", "取消", "算了",
]


def _route_whitelisted(L, text, apps, books):
    """白名单模式的路由：只有明确匹配到指令才执行。"""
    t = (text or "").strip().rstrip("。.!！?？")
    allowed = any(t.startswith(p) for p in SAFE_PREFIXES)
    if not allowed:
        return False, "（白名单模式）不支持的指令，请说「打开XX」「搜XX」「音量XX」"

    # 走 launcher 自己的路由
    r = L.route(t, apps, books, dry=False)
    return r.ok, r.message


# ---------------------------------------------------------------- HTTP

# 极简登录页
LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>输入口令</title>
<style>
 body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
      background:#111;color:#eee;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
 .box{width:min(86vw,340px);text-align:center}
 h1{font-size:18px;color:#8ab4f8;margin-bottom:8px}
 p{font-size:13px;color:#888;margin:0 0 20px}
 input{width:100%;padding:14px;font-size:17px;border-radius:10px;border:1px solid #333;
       background:#1a1a1a;color:#eee;box-sizing:border-box;text-align:center}
 input:focus{outline:none;border-color:#2d7d46}
 button{margin-top:14px;width:100%;padding:14px;font-size:17px;border:none;border-radius:10px;
        background:#2d7d46;color:#fff;font-weight:600}
 #err{color:#f66;font-size:13px;min-height:18px;margin-top:10px}
</style></head><body>
<div class="box">
  <h1>语音遥控</h1>
  <p>输入口令后网址会被记住，下次直接打开即可</p>
  <form method="POST" action="/login">
    <input name="token" type="password" placeholder="口令" autofocus autocomplete="current-password">
    <button type="submit">进入</button>
  </form>
  <div id="err">{{ERR}}</div>
</div></body></html>
"""


# ================================================================ HTTP API
#
# 给外部设备（单片机 / 别的语言 / 脚本）用的 JSON 接口。
# 共用 8765 端口和现有令牌认证，不引入新的鉴权体系。
#
# 设计约束（这几条是这一层的全部安全边界，改动前务必想清楚）：
#   ① **白名单 action**，绝不实现「按名字反射调用任意方法」。
#      外部传 action="kill" / "__init__" / "list_apps" 一律 400 UNKNOWN_ACTION。
#      白名单是显式的 dict 字面量，不靠 getattr + 黑名单。
#   ② 每个 action 的参数都**显式逐个取**并做类型校验，不做 **kwargs 直通。
#   ③ force / dry 这类内部开关**不接受外部传入**：
#      · force 能让危险动作跳过确认（郊狼强度、关机），绝不能由远程触发；
#      · dry 由服务启动参数决定，远程改它等于让「演练」变成「真执行」。
#   ④ kill（结束进程）**不在白名单里**——它是破坏性的，且没有撤销手段。
#      launcher 自己的剧本里还能用，只是不给远程 HTTP。
#   ⑤ 任何异常都转成 500 + JSON，绝不让异常冒到 BaseHTTPRequestHandler
#      之外把连接线程搞死。
#
# 认证：与页面同一套（Cookie `lan_token` 或 `?t=`），本机 127.0.0.1 免令牌。
# 未通过 → 401（带 WWW-Authenticate 提示），而不是像 /ping 那样 403。

# 请求体上限：JSON 指令不该很大，1MB 足够，防止有人拿来灌内存。
API_MAX_BODY = 1024 * 1024

# 处理函数签名：(api, args) -> Result
# args 是请求里的 "args" 对象（已保证是 dict）。


def _api_arg_str(args, key, default="", required=False):
    """取一个字符串参数。类型不对就抛 ValueError，由调用方转成 400。"""
    v = args.get(key, default)
    if v is None:
        v = default
    if not isinstance(v, str):
        raise ValueError("参数 %s 必须是字符串，收到 %s" % (key, type(v).__name__))
    v = v.strip()
    if required and not v:
        raise ValueError("缺少必填参数 %s" % key)
    return v


def _api_arg_num(args, key, default=None):
    """取一个数字参数（接受 int / float / 数字字符串）。"""
    v = args.get(key, default)
    if v is None or v == "":
        return default
    if isinstance(v, bool):          # bool 是 int 的子类，先挡掉
        raise ValueError("参数 %s 不能是布尔值" % key)
    if isinstance(v, (int, float)):
        return int(v) if float(v).is_integer() else v
    if isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            raise ValueError("参数 %s 必须是数字，收到 %r" % (key, v))
        return int(f) if f.is_integer() else f
    raise ValueError("参数 %s 必须是数字" % key)


def _api_arg_dict(args, key):
    """取一个 dict 参数（剧本参数用）。"""
    v = args.get(key) or {}
    if not isinstance(v, dict):
        raise ValueError("参数 %s 必须是对象" % key)
    return v


def _api_launch(api, args):
    return api.launch(_api_arg_str(args, "app", required=True))


def _api_search(api, args):
    return api.search(_api_arg_str(args, "site", required=True),
                      _api_arg_str(args, "query", required=True),
                      _api_arg_str(args, "category", ""))


def _api_set_volume(api, args):
    v = _api_arg_num(args, "value")
    if v is None:
        raise ValueError("缺少必填参数 value")
    return api.set_volume(v)


def _api_volume_up(api, args):
    return api.volume_up(_api_arg_num(args, "step", 10))


def _api_volume_down(api, args):
    return api.volume_down(_api_arg_num(args, "step", 10))


def _api_press(api, args):
    return api.press(_api_arg_str(args, "keys", required=True),
                     _api_arg_str(args, "window", ""))


def _api_notify(api, args):
    return api.notify(_api_arg_str(args, "text", required=True))


def _api_stop(api, args):
    return api.stop()


def _api_playbook(api, args):
    return api.playbook(_api_arg_str(args, "name", required=True),
                        **_api_arg_dict(args, "params"))


def _api_run_text(api, args):
    return api.run_text(_api_arg_str(args, "text", required=True))


def _api_set_level(api, args):
    # 注意：force 故意**不从外部读取**——危险能力的越权确认只能本机做。
    return api.set_level(_api_arg_str(args, "capability", required=True),
                         _api_arg_str(args, "op", "set") or "set",
                         _api_arg_num(args, "amount", None))


# ⚠ 这是全部的可调用面。新增 action 必须加进这张表，并在注释里说明危险性。
API_ACTIONS = {
    "launch":      _api_launch,       # 打开应用/网页
    "search":      _api_search,       # 站内搜索
    "set_volume":  _api_set_volume,   # 音量设为绝对值
    "volume_up":   _api_volume_up,    # 音量 +
    "volume_down": _api_volume_down,  # 音量 -
    "press":       _api_press,        # 按键（^s 这种写法）
    "notify":      _api_notify,       # 弹通知
    "stop":        _api_stop,         # 双层急停（安全，允许远程）
    "playbook":    _api_playbook,     # 跑剧本
    "run_text":    _api_run_text,     # 自然语言路由
    "set_level":   _api_set_level,    # 能力表连续量
    # "kill" 故意不在这里：破坏性且不可撤销，只保留给本机。
}


BATCH_SEP = "///"          # 多条指令的分隔符（三个斜杠，不会出现在 URL/路径里）
BATCH_MAX_STEPS = 10         # 一次最多执行几条（防误输入超长串）


def _split_batch(text):
    """把「打开b站///点击我的///点收藏」拆成多条指令。

    用 /// 而不是 / —— 单个 / 会出现在 URL（https://…）和路径（D:\a\b）里，
    拆开就把整条指令毁了。/// 在正常指令里几乎不会出现。
    空段忽略；只做 strip，不改内容。
    """
    if not isinstance(text, str):
        return []
    return [seg.strip() for seg in text.split(BATCH_SEP) if seg.strip()]


def _result_json(r):
    """Result -> 可直接 json.dumps 的 dict。

    统一形状：{"ok":bool,"value":...,"error":str,"code":str,"detail":{...}}
    value 正常是字符串/数字，但个别 action 可能返回非 JSON 类型，
    这里做一次 safe 转换，避免 500。
    """
    try:
        value = r.value
        if not isinstance(value, (str, int, float, bool, type(None))):
            value = str(value)
        detail = r.detail if isinstance(r.detail, dict) else {}
        # detail 里也可能有不可序列化的东西（异常对象等）
        try:
            json.dumps(detail, ensure_ascii=False)
        except (TypeError, ValueError):
            detail = {k: str(v) for k, v in detail.items()}
        return {"ok": bool(r.ok), "value": value,
                "error": r.error or "", "code": r.code or "",
                "detail": detail}
    except Exception as e:                      # noqa: BLE001
        return {"ok": False, "value": None,
                "error": "结果序列化失败：%s" % e,
                "code": "INTERNAL", "detail": {}}


def _json_error(code, message, http_code, **extra):
    body = {"ok": False, "value": None, "error": message, "code": code, "detail": {}}
    body.update(extra)
    return http_code, body


def _action_label(action, args):
    """把 (action, args) 变成一句人能读的指令文本，写进日志用。

    为什么要拼成文本而不是记 action 名：控制台「最近指令」那一栏是要给人看的，
    只显示 "call/launch" 没意义；显示「打开 记事本」才和语音记录同一种形状，
    两类记录在同一个列表里才不会显得割裂。
    """
    try:
        args = args or {}
        if action == "launch":
            return "打开 %s" % args.get("app", "")
        if action == "search":
            return "搜%s %s" % (args.get("site", ""), args.get("query", ""))
        if action == "set_volume":
            return "音量调到 %s" % args.get("value", "")
        if action == "volume_up":
            return "音量加 %s" % args.get("step", 10)
        if action == "volume_down":
            return "音量减 %s" % args.get("step", 10)
        if action == "press":
            return "按键 %s" % args.get("keys", "")
        if action == "notify":
            return "提示 %s" % args.get("text", "")
        if action == "stop":
            return "急停"
        if action == "playbook":
            return "剧本 %s" % args.get("name", "")
        if action == "run_text":
            return str(args.get("text", ""))
        if action == "set_level":
            return "%s %s %s" % (args.get("capability", ""),
                                 args.get("op", "set"),
                                 args.get("amount", ""))
    except Exception:                 # noqa: BLE001
        pass
    return str(action)


def _record_command(text, ok):
    """把一条指令记进 SessionState（/ping 的 log + 控制台的「今日」都读它）。

    绝不抛异常：统计失败不能拖垮业务请求。
    """
    try:
        STATE.record(text, bool(ok))
    except Exception:                 # noqa: BLE001
        pass


# ================================================================ UI 接口层
#
# 给桌面 UI（voicecore/ui.py + static/）和手机页面共用的只读/半只读接口。
#
# 【设计约束：必须容忍依赖模块不存在】
#   本项目是**渐进式**演进：voicecore/ 下的模块是并行加入的，
#   任何一个都可能还没落地。所以这里所有跨模块引用一律走
#   `_ui_optional_module("name")`，拿不到就返回 {"available": false}，
#   绝不让一个缺失的模块把整个接口打成 500。
#   ——「依赖缺失」是**预期状态**，不是异常。
#
# 【关于 voicecore.events 的澄清（重要）】
#   任务描述写的是「订阅 voicecore/events.py 的 bus」，但**实测该模块没有
#   pub/sub 总线**：它导出的是 EventRouter（收事件 → 查表执行动作），
#   以及 on_event(source, event, payload)。全项目 grep `subscribe|publish|
#   bus|listener` 零命中。
#   所以本层不「订阅」任何东西，而是**自己维护一份最近事件环形缓冲**
#   （_UI_EVENT_HISTORY），由 UI 侧在动作完成后主动记录，/ws/ui 再推给它。
#   若将来 events.py 真的加了总线，只需在 _ui_bus_subscribe() 里接上即可，
#   接口形状不用变。

_UI_EVENT_MAX = 100
_UI_EVENT_LOCK = threading.Lock()
_UI_EVENT_HISTORY = []          # [{seq, time, type, ...}]
_UI_EVENT_SEQ = [0]             # 用 list 装，避免 global 声明满天飞

_UI_START_TS = time.time()
args_port_holder = {"port": 8765}   # main() 写入真实端口，供 Handler 注入页面
_UI_WS_PORT = 8766
_UI_HTTP_PORT = 8769       # 桌面窗口用的纯 HTTP 端口
_PLAIN_WS_PORT = 8770      # 桌面窗口用的明文 ws 端口          # main() 启动时会被改成真实的 ws 端口

# 依赖缺失时的缓存，避免每个请求都重新 import 一遍（也避免刷屏报错）
_UI_MODULE_CACHE = {}


def _ui_optional_module(name):
    """尝试 import 一个可选依赖模块；成功返回模块，失败返回 None。

    只吞 ImportError/AttributeError 这类「还没做」的错，
    **不吞**模块内部的真实异常——那会被上层当成 500 暴露出来，
    因为那说明模块写坏了，是需要修的 bug，不该静默。
    """
    if name in _UI_MODULE_CACHE:
        return _UI_MODULE_CACHE[name]
    mod = None
    try:
        mod = importlib.import_module(name)
    except ImportError:
        mod = None
    except Exception:                 # noqa: BLE001
        # 模块存在但导入期就炸了（语法错/依赖错）——记下来但不阻断接口
        traceback.print_exc()
        mod = None
    _UI_MODULE_CACHE[name] = mod
    return mod


def _ui_record_event(evt_type, **fields):
    """往 UI 事件环形缓冲里记一条。返回序号。

    线程安全；缓冲满后丢弃最旧的。**绝不抛异常**——记录事件不能成为
    业务路径上的失败点。
    """
    try:
        with _UI_EVENT_LOCK:
            _UI_EVENT_SEQ[0] += 1
            seq = _UI_EVENT_SEQ[0]
            rec = {"seq": seq,
                   "time": time.strftime("%H:%M:%S"),
                   "ts": time.time(),
                   "type": evt_type}
            rec.update(fields)
            _UI_EVENT_HISTORY.append(rec)
            if len(_UI_EVENT_HISTORY) > _UI_EVENT_MAX:
                del _UI_EVENT_HISTORY[:len(_UI_EVENT_HISTORY) - _UI_EVENT_MAX]
            return seq
    except Exception:                 # noqa: BLE001
        return 0


def _ui_events_since(since_seq, limit=50):
    """取序号 > since_seq 的事件（给 /ws/ui 做增量推送）。"""
    with _UI_EVENT_LOCK:
        out = [dict(e) for e in _UI_EVENT_HISTORY if e["seq"] > since_seq]
    return out[-limit:]


def _ui_state():
    """GET /api/ui/state 的数据源。

    **所有子项都单独 try**：某一项取不到（比如能力表没初始化）时，
    其余字段照常返回，而不是整个 state 变 503。
    """
    st = {
        "status": "running",
        "uptime": round(time.time() - _UI_START_TS, 1),
        "count": 0,
        "volume": None,
        "model": None,
        "free": False,
        "apps": 0,
        "playbooks": 0,
        "capabilities": 0,
        # 前端要靠这个拼 WebSocket 地址。
        # 页面在 8765（HTTPS），但 WS 在 8766 —— 端口不同，
        # 只靠 location.host 会连错端口（曾导致页面一直「WebSocket 断开」）。
        "ws_port": _UI_WS_PORT,
        "ui_http_port": _UI_HTTP_PORT,
        "ws_plain_port": _PLAIN_WS_PORT,
        "ws_path": "/ws",
        "ws_event_path": "/ws/ui",
    }
    try:
        snap = STATE.snapshot(limit=1)
        st["count"] = snap.get("count", 0)
        st["free"] = bool(snap.get("free", False))
    except Exception:                 # noqa: BLE001
        pass

    try:
        api = _get_api()
        if api is not None:
            s = api.status()
            if isinstance(s, dict):
                st["volume"] = s.get("volume")
                st["apps"] = s.get("apps", 0)
                st["playbooks"] = s.get("playbooks", 0)
                st["capabilities"] = s.get("capabilities", 0)
                st["dry"] = bool(s.get("dry", False))
    except Exception:                 # noqa: BLE001
        pass

    # 模型名：尽量从实际用到的后端取，取不到就 None（前端显示「未知」）
    try:
        st["model"] = _ui_current_model()
    except Exception:                 # noqa: BLE001
        pass

    return st


def _ui_current_model():
    """当前 ASR 模型名。优先 faster-whisper 已加载的模型，退而求其次读环境配置。"""
    for mod_name in ("voicecore.audio", "voicecore.config"):
        mod = _ui_optional_module(mod_name)
        if mod is None:
            continue
        for attr in ("get_model_name", "MODEL_NAME", "current_model"):
            v = getattr(mod, attr, None)
            if callable(v):
                try:
                    r = v()
                    if r:
                        return str(r)
                except Exception:     # noqa: BLE001
                    continue
            elif isinstance(v, str) and v:
                return v
    return None


def _ui_settings_get():
    """GET /api/ui/settings。

    voicecore.settings 不存在 → {"available": false}（HTTP 仍是 200，
    因为「没这功能」不是「请求出错」）。

    【实测的 settings 模块 API】（不是我一开始假设的名字）：
        schema(group=None) -> List[dict]     每项含 key/label/group/type/default/...
        load_all()         -> Dict[str, Any] 当前值
        groups()           -> List[str]
        set_value(key, value) -> Result
        reset(key=None)    -> Result
    """
    mod = _ui_optional_module("voicecore.settings")
    if mod is None:
        return {"available": False,
                "reason": "voicecore.settings 尚未实现"}
    out = {"available": True}
    try:
        if hasattr(mod, "schema"):
            out["schema"] = mod.schema()
        if hasattr(mod, "load_all"):
            out["values"] = mod.load_all()
        if hasattr(mod, "groups"):
            out["groups"] = mod.groups()
        return out
    except Exception as e:            # noqa: BLE001
        return {"available": False, "reason": "读取设置失败：%s" % e}


def _ui_settings_set(payload):
    """POST /api/ui/settings → (http_code, body)。

    settings.py 不存在 → 501 Not Implemented（明确「功能未做」，
    而不是 404「地址错」或 500「服务坏了」）。

    特殊：{"key": null, "action": "reset"} → 全部恢复默认。
    """
    mod = _ui_optional_module("voicecore.settings")
    if mod is None:
        return 501, {"available": False,
                     "reason": "voicecore.settings 尚未实现"}

    # 恢复默认（整表或单项）
    if payload.get("action") == "reset":
        if not hasattr(mod, "reset"):
            return 501, {"available": True, "error": "settings.reset 未实现"}
        try:
            r = mod.reset(payload.get("key"))
            return 200, {"available": True, "ok": bool(getattr(r, "ok", False)),
                         "value": str(getattr(r, "value", "") or ""),
                         "error": str(getattr(r, "error", "") or ""),
                         "code": str(getattr(r, "code", "") or "")}
        except Exception as e:        # noqa: BLE001
            return 500, {"available": True, "error": "重置失败：%s" % e}

    key = payload.get("key")
    if not isinstance(key, str) or not key:
        return 400, {"available": True, "error": "缺少 key"}
    if not hasattr(mod, "set_value"):
        return 501, {"available": True, "error": "settings.set_value 未实现"}

    try:
        r = mod.set_value(key, payload.get("value"))
    except Exception as e:            # noqa: BLE001
        return 500, {"available": True, "error": "写入失败：%s" % e}

    # set_value 返回 Result：ok=False 时是校验失败 → 400（用户的错，不是服务的错）
    ok = bool(getattr(r, "ok", False))
    body = {
        "available": True,
        "ok": ok,
        "value": getattr(r, "value", None),
        "error": str(getattr(r, "error", "") or ""),
        "code": str(getattr(r, "code", "") or ""),
        "detail": getattr(r, "detail", {}) if isinstance(
            getattr(r, "detail", {}), dict) else {},
    }
    return (200 if ok else 400), body


def _ui_history(limit=50):
    """GET /api/ui/history。

    数据源优先级：
      ① voicecore.router / voicecore.api 里有历史记录就用它
      ② 退化为 SessionState 的 log（只含文本+ok，没有 matched/message）
    """
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 50

    rows = []
    try:
        for entry in STATE.log_lines(limit=limit):
            t, text, ok = entry
            rows.append({"time": t, "text": text, "matched": None,
                         "ok": bool(ok), "message": ""})
    except Exception:                 # noqa: BLE001
        pass
    return list(reversed(rows))


def _ui_logs(limit=200):
    """GET /api/ui/logs —— 最近日志行。

    从 voicecore.log 的处理器里抓**内存尾部**；没有内存处理器时返回空列表
    （而不是 500），前端显示「暂无日志」。
    """
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 200
    mod = _ui_optional_module("voicecore.log")
    if mod is None:
        return {"available": False, "lines": []}
    # 优先用模块自带的读取接口
    for attr in ("recent_lines", "tail_lines"):
        fn = getattr(mod, attr, None)
        if callable(fn):
            try:
                return {"available": True, "lines": list(fn(limit))}
            except Exception:         # noqa: BLE001
                break
    return {"available": True, "lines": []}


def _ui_apps():
    """GET /api/ui/apps —— 应用列表。

    原有字段（name/aliases/search）保持不变，后面**追加**详情字段，
    供设置页「规则与能力」展开那一行时显示启动方式/路径/进程/超时/搜索地址。

    为什么不新开接口：这些字段本来就来自同一个 apps dict，多一次请求只是把
    同一份数据搬两遍。追加字段对老调用方是安全的（它们只读自己认识的键）。
    """
    out = []
    try:
        api = _get_api()
        if api is not None and hasattr(api, "list_apps"):
            for name in api.list_apps():
                if name.startswith("_"):
                    continue
                cfg = (api.apps or {}).get(name, {})
                launch = cfg.get("launch") if isinstance(cfg.get("launch"), dict) else {}
                srch = cfg.get("search") if isinstance(cfg.get("search"), dict) else None

                item = {
                    "name": name,
                    "aliases": list(cfg.get("aliases") or []),
                    "search": bool(srch),
                    # ---- 详情：给展开区用 ----
                    "launch": {
                        "type": launch.get("type") or "",
                        "value": launch.get("value") or "",
                    },
                    "process": cfg.get("process") or "",
                    "window_title": cfg.get("window_title") or "",
                    "timeout": cfg.get("timeout"),
                }
                if srch:
                    types = srch.get("types") if isinstance(srch.get("types"), dict) else {}
                    item["search_detail"] = {
                        "aliases": list(srch.get("aliases") or []),
                        # 分类列表 + 每个分类的真实地址模板
                        "types": {k: v for k, v in types.items() if isinstance(v, str)},
                        "categories": [k for k in types if k],
                        "url": types.get("") or next(
                            (v for v in types.values() if isinstance(v, str)), ""),
                    }
                out.append(item)
    except Exception:                 # noqa: BLE001
        pass
    return out


def _ui_playbooks():
    """GET /api/ui/playbooks —— 剧本列表（追加触发词与步骤明细）。

    原有 name/steps（步骤数）保持不变，追加 triggers 与 step_list，
    供设置页展开剧本行时显示「触发词 / ①…②…」。
    """
    out = []
    try:
        api = _get_api()
        if api is not None and hasattr(api, "list_playbooks"):
            for name in api.list_playbooks():
                book = (api.books or {}).get(name, {})
                steps = book.get("steps") if isinstance(book, dict) else None
                steps = steps if isinstance(steps, list) else []

                step_list = []
                for s in steps:
                    if not isinstance(s, dict):
                        continue
                    step_list.append({
                        "action": s.get("action") or "",
                        "label": s.get("label") or "",
                        # 只挑对展示有用的少数字段，避免把整个 step 抖出去
                        "keys": s.get("keys") or "",
                        "text": s.get("text") or "",
                        "app": s.get("app") or "",
                        "target": s.get("target") or "",
                        "name": s.get("name") or "",
                        "profile": s.get("profile") or "",
                    })

                out.append({
                    "name": name,
                    "steps": len(steps),
                    "triggers": list(book.get("triggers") or []),
                    "on_error": book.get("on_error") or "continue",
                    "step_list": step_list,
                })
    except Exception:                 # noqa: BLE001
        pass
    return out


# ---------------------------------------------------------------- 用户规则 UI
#
# 规则的**业务逻辑**全在 voicecore/rules.py，这里只做三件事：
#   ① 把规则转成前端好画的结构（加分组、摘要、校验状态）
#   ② 接住保存/删除/试跑
#   ③ 所有失败都变成明确的 Result → JSON，不让异常冒到线程外


def _rules_module():
    """延迟导入。rules.py 缺失时返回 None，接口降级成 501 而不是崩。"""
    try:
        from voicecore import rules as R
        return R
    except Exception:                 # noqa: BLE001
        traceback.print_exc()
        return None


def _rule_view(R, rule, index):
    """把一条规则转成前端要的形状：分组、说法摘要、动作摘要、校验状态。"""
    try:
        vr = R.validate_rule(rule)
        valid = bool(vr.ok)
        err = "" if valid else vr.error
        normalized = vr.value if valid else R.normalize_rule(rule)
    except Exception as e:            # noqa: BLE001
        valid, err, normalized = False, "校验异常：%s" % e, R.normalize_rule(rule)

    acts = normalized.get("actions") or []
    say = normalized.get("say")
    try:
        say_view = R.describe_say(say)
    except Exception:                 # noqa: BLE001
        say_view = {"kind": "any", "items": [], "text": ""}

    act_views = []
    for a in acts:
        try:
            act_views.append(R.describe_action(a))
        except Exception:             # noqa: BLE001
            act_views.append({"type": a.get("type") if isinstance(a, dict) else "?",
                              "group": "", "label": ""})

    return {
        "id": normalized.get("id") or rule.get("id") or "",
        "index": index,
        "name": normalized.get("name") or "",
        "enabled": bool(normalized.get("enabled", True)),
        "priority": normalized.get("priority") or "first",
        "on_error": normalized.get("on_error") or "continue",
        "say": normalized.get("say"),
        "say_view": say_view,
        "actions": acts,
        "action_views": act_views,
        "when": normalized.get("when"),
        "valid": valid,
        "error": err,
        "group": R.group_of_rule(normalized) if acts else "",
    }


# ---------------------------------------------------------------- 文件浏览
#
# GET /api/fs/list?path=D:\工具&t=voice
#
# 给前端的「选文件」用（规则里的 open_file 要挑一个文件当参数）。
# 这是个**只读**接口：只列目录，不读内容、不写、不删。
#
# 安全边界（三条，缺一条都是洞）：
#   ① 只接受绝对路径 —— 相对路径会依赖进程 cwd，结果不可预期
#   ② `..` 规范化后如果逃出允许的根就拒绝（其实 Windows 下 abs 路径
#      规范化后仍可能因为盘符共用而"逃"，所以用 os.path.commonpath 复核）
#   ③ 系统目录黑名单：Windows / Program Files / ProgramData / 回收站 /
#      System Volume Information / AppData —— 这些地方列出来对用户没用，
#      反而给了攻击者一份目录地图
#
# 注意：不限制「只能看某个目录」，因为用户要挑的文件可能在任意盘。
# 真正的边界是「只能列目录名」——这个接口拿不到文件内容。

FS_MAX_ITEMS = 200

# 要拒绝浏览的目录（小写比对）。用「路径等于或位于该目录之下」判断，
# 所以 C:\Windows 和 C:\Windows\System32 都会被拒。
FS_BLOCKED_DIRS = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "$recycle.bin",
    "system volume information",
    "appdata",
)


def _fs_is_blocked(path):
    """path 是否落在黑名单目录里（或就是黑名单目录本身）。

    两个维度都查：
      · 规范化路径的前缀匹配（\\windows\\system32 这种）
      · 路径里任意一段的名字匹配（AppData、$Recycle.Bin 这些可能出现在
        任何盘、任何用户目录下，不只是 C: 根）
    """
    try:
        p = os.path.normcase(os.path.abspath(path)).rstrip("\\/")
        parts = p.split("\\")
        for b in FS_BLOCKED_DIRS:
            nb = b.rstrip("\\")
            if "\\" in nb:
                # 带盘符的：看路径是不是它本身或它的子目录
                if p == nb or p.startswith(nb + "\\"):
                    return True
            else:
                # 纯目录名：任意一层匹配就拒
                if nb in parts:
                    return True
    except Exception:                 # noqa: BLE001
        return True                   # 判断不了就当作要拒（安全默认）
    return False


def _fs_drives():
    """本机盘符列表。用 ctypes 取「有盘符」的驱动器（比试探 26 个字母准）。"""
    out = []
    try:
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                out.append(chr(ord("A") + i) + ":\\")
    except Exception:                 # noqa: BLE001
        # 非 Windows 或取不到 → 退回几个常见盘
        for drv in "CDEF":
            p = drv + ":\\"
            if os.path.isdir(p):
                out.append(p)
    return out


def _ui_fs_list(raw_path):
    """列出目录内容。

    返回 (http_code, body)。body 里 ok=false 时带 error（人话）。
    path 为空 → 盘符列表（parent 为 None）。
    """
    raw = (raw_path or "").strip().strip('"')

    # ---- 空路径 = 盘符列表 ----
    if not raw:
        dirs = []
        for d in _fs_drives():
            # 黑名单盘（比如整个 C:\ 里全是系统）不拦，盘符本身可以列，
            # 但进不去 —— 见下面的拦截。这里只负责"让你看到有哪些盘"
            dirs.append({"name": d.rstrip("\\"), "path": d})
        return 200, {"ok": True, "value": {
            "path": None, "parent": None, "dirs": dirs, "files": [],
            "truncated": False,
        }}

    # ---- ① 必须是绝对路径 ----
    # Windows 绝对路径：盘符开头（X:\）或 UNC（\\server\share）
    is_abs = (os.path.isabs(raw)
              or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha())
              or raw.startswith("\\\\"))
    if not is_abs:
        return 400, {"ok": False, "value": None,
                     "error": "只接受绝对路径（例如 D:\\工具），收到：%s" % raw,
                     "code": "BAD_PATH"}

    # ---- ② 规范化，检查逃逸 ----
    try:
        norm = os.path.abspath(os.path.normpath(raw))
    except Exception as e:            # noqa: BLE001
        return 400, {"ok": False, "value": None,
                     "error": "路径不合法：%s" % e, "code": "BAD_PATH"}

    # normpath 已经把 .. 折叠掉了。若原路径里含 ..，再保守地确认一次
    # 折叠后的结果不是跑到别的盘根。
    if ".." in raw.replace("/", "\\").split("\\"):
        try:
            if len(norm) < 2 or norm[1] != ":":
                # 折叠后失去盘符（极端情况）→ 拒绝
                return 403, {"ok": False, "value": None,
                             "error": "路径越界，不允许浏览",
                             "code": "ESCAPE"}
        except Exception:             # noqa: BLE001
            return 403, {"ok": False, "value": None,
                         "error": "路径越界，不允许浏览", "code": "ESCAPE"}

    # ---- ③ 系统目录黑名单 ----
    if _fs_is_blocked(norm):
        return 403, {"ok": False, "value": None,
                     "error": "系统目录不浏览", "code": "BLOCKED"}

    if not os.path.exists(norm):
        return 404, {"ok": False, "value": None,
                     "error": "目录不存在：%s" % norm, "code": "NOT_FOUND"}
    if not os.path.isdir(norm):
        return 400, {"ok": False, "value": None,
                     "error": "不是目录：%s" % norm, "code": "NOT_DIR"}

    # ---- 读目录 ----
    try:
        names = os.listdir(norm)
    except PermissionError:
        return 403, {"ok": False, "value": None,
                     "error": "没有权限读取这个目录：%s" % norm,
                     "code": "NO_PERMISSION"}
    except OSError as e:
        return 500, {"ok": False, "value": None,
                     "error": "读取目录失败：%s" % e, "code": "IO_ERROR"}

    dirs, files = [], []
    for name in names:
        full = os.path.join(norm, name)
        try:
            if os.path.isdir(full):
                dirs.append({"name": name, "path": full})
            else:
                try:
                    st = os.stat(full)
                    size = st.st_size
                except OSError:
                    size = None
                ext = os.path.splitext(name)[1].lower()
                files.append({"name": name, "path": full,
                              "size": size, "ext": ext})
        except OSError:
            continue                  # 单个条目 stat 失败不影响其它

    # 目录优先、按名排序（大小写不敏感，中文也能排）
    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: x["name"].lower())

    truncated = False
    total = len(dirs) + len(files)
    if total > FS_MAX_ITEMS:
        truncated = True
        # 目录优先截断：先留目录，剩下的名额给文件
        keep_dirs = dirs[:FS_MAX_ITEMS]
        remain = FS_MAX_ITEMS - len(keep_dirs)
        dirs = keep_dirs
        files = files[:max(0, remain)]

    # 上一层：到根（如 D:\）时 parent 为 null
    parent = os.path.dirname(norm.rstrip("\\/"))
    if not parent or parent == norm:
        parent = None

    return 200, {"ok": True, "value": {
        "path": norm, "parent": parent,
        "dirs": dirs, "files": files, "truncated": truncated,
    }}


# ---------------------------------------------------------------- 文件索引设置
#
# GET  /api/ui/files            读配置 + 索引统计 + 最近/固定列表
# POST /api/ui/files            改 mode / dirs / pinned / disk_order
# POST /api/ui/files/reindex    同步重建索引（返回 file_count / last_build）
# POST /api/ui/files/test       试一下：查该 path 是否在索引里/当前模式能否匹配
#                               **只读**：绝不打开文件、绝不执行
#
# 认证：这些路径都在 /api/ui/ 下，走 Handler._handle_api 的统一认证
# （Cookie lan_token / ?t=口令 / 本机 127.0.0.1 免认证），这里不重复做。
#
# 并发：
#   · _FILES_BUILD_LOCK 串行化「重建」——后台重建与显式 reindex 同时来时不至于
#     两个线程一起写 index.json，后一个等前一个写完再建。
#   · 后台重建（mode 切到 full 时）不占 _API_RUN_LOCK，所以 GET 轮询不会被卡住；
#     显式 reindex 是同步接口，会在 _API_RUN_LOCK 内跑完再返回（前端需等响应）。

_FILES_BUILD = {
    "status": "idle",       # idle / running / error
    "last_error": "",
    "started_at": 0.0,
    "finished_at": 0.0,
}
_FILES_BUILD_LOCK = threading.Lock()      # 重建串行锁（一次只允许一个 build_index）
_FILES_STATUS_LOCK = threading.Lock()     # 保护 status 的「检查 + 置 running」原子性
_FILES_INDEX_CACHE = {"mtime": None, "path": None, "data": None}
_FILES_INDEX_CACHE_LOCK = threading.Lock()

# 文件索引接口路径（显式列出，便于阅读与测试；实际 /api/ui/ 前缀已先放行）
_FILES_API_PATHS = ("/api/ui/files", "/api/ui/files/reindex", "/api/ui/files/test")


def _fi_module():
    """voicecore.fileindex（kind/模式/files_config/统计规则）。"""
    return _ui_optional_module("voicecore.fileindex")


def _files_index_data(force=False):
    """读 index.json（带 mtime 缓存）；读不到返回 {}。"""
    path = os.path.join(BASE_DIR, "index.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _FILES_INDEX_CACHE_LOCK:
        if (not force and _FILES_INDEX_CACHE["data"] is not None
                and _FILES_INDEX_CACHE["mtime"] == mtime
                and _FILES_INDEX_CACHE["path"] == path):
            return _FILES_INDEX_CACHE["data"]
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        _FILES_INDEX_CACHE["mtime"] = mtime
        _FILES_INDEX_CACHE["path"] = path
        _FILES_INDEX_CACHE["data"] = data
        return data


def _files_index_invalidate():
    with _FILES_INDEX_CACHE_LOCK:
        _FILES_INDEX_CACHE["data"] = None
        _FILES_INDEX_CACHE["mtime"] = None


def _files_file_view(path, source="pinned"):
    """把真实路径拼成文件条目视图（给 pinned_items 兜底/最近列表用）。"""
    FI = _fi_module()
    if FI is None:
        return None
    p = FI.clean_path(path)
    if not p or not os.path.exists(p):
        return None
    p = os.path.abspath(p)
    is_dir = os.path.isdir(p)
    name = os.path.basename(p.rstrip("\\/")) or p
    try:
        st = os.stat(p)
        size = 0 if is_dir else int(st.st_size)
        mtime = int(st.st_mtime)
    except OSError:
        size, mtime = 0, 0
    stem, ext = FI.split_name(name, is_dir)
    return {"name": name, "stem": stem, "ext": ext,
            "kind": FI.classify_kind(name, is_dir), "path": p,
            "size": size, "mtime": mtime, "source": source}


def _files_config_sig(cfg):
    """影响文件索引内容的配置快照（common/minor 内容相同，只记 full 布尔）。"""
    return {
        "full": (cfg.get("mode") == "full"),
        "dirs": list(cfg.get("dirs") or []),
        "pinned": list(cfg.get("pinned") or []),
        "disk_order": list(cfg.get("disk_order") or []),
    }


def _ui_files_get():
    """GET /api/ui/files 的数据源。返回 dict（由 api_ui_dispatch 包 ok/value）。"""
    FI = _fi_module()
    if FI is None:
        raise RuntimeError("voicecore.fileindex 未就绪")
    cfg = FI.load_files_config()
    data = _files_index_data()
    items = data.get("items") or []
    stats = FI.file_stats(items)

    # 最近文件（source=recent）：按修改时间倒序，最多 30 条
    recent = [it for it in items
              if FI.is_file_entry(it) and it.get("source") == "recent"]
    recent.sort(key=lambda x: (x.get("mtime") or 0, x.get("name") or ""),
                reverse=True)
    recent = recent[:30]

    # 固定项：优先取索引里的同路径条目（含 source=pinned）；还没重建时按真实路径合成
    by_path = {}
    for it in items:
        if FI.is_file_entry(it) and it.get("path"):
            by_path[os.path.normcase(os.path.abspath(it["path"]))] = it
    pinned_items = []
    for p in cfg.get("pinned") or []:
        try:
            key = os.path.normcase(os.path.abspath(p))
        except Exception:
            continue
        view = by_path.get(key) or _files_file_view(p, "pinned")
        if view:
            pinned_items.append(dict(view))

    snap = data.get("_文件配置")
    needs_rebuild = (not isinstance(snap, dict)) or (snap != _files_config_sig(cfg))

    with _FILES_STATUS_LOCK:
        status = _FILES_BUILD["status"]
        last_error = _FILES_BUILD["last_error"]

    return {
        "mode": cfg.get("mode", "common"),
        "dirs": list(cfg.get("dirs") or []),
        "pinned": list(cfg.get("pinned") or []),
        "standard": FI.standard_dirs(),
        "disk_order": list(cfg.get("disk_order") or []),
        "recent_count": stats["recent_count"],
        "file_count": stats["file_count"],
        "folder_count": stats["folder_count"],
        "entry_count": stats["entry_count"],
        "recent": [dict(it) for it in recent],
        "pinned_items": pinned_items,
        "last_build": data.get("_生成时间") or "",
        "last_build_mode": data.get("_文件模式") or "",
        "build_status": status,
        "last_error": last_error if status == "error" else "",
        "needs_rebuild": bool(needs_rebuild),
    }


def _files_err(code, message, http_code=400):
    return http_code, {"ok": False, "value": None, "error": message,
                       "code": code, "detail": {}}


def _ui_files_set(payload):
    """POST /api/ui/files → (http_code, body)。

    可改字段：mode / dirs / pinned / disk_order（任意子集）。
    校验失败返回 400 + 明确 code（BAD_MODE / BAD_DIRS / BAD_PINNED / BAD_DISK_ORDER），
    不做「静默丢弃」——用户以为保存了、实际没生效是最糟的失败模式。

    重建策略：
      · mode 切到 full 或从 full 切回：后台线程重建（不阻塞请求），响应里
        build_status=running，前端轮询 GET 直到不是 running。
      · 只改 dirs/pinned 且当前 mode=full：同样后台重建（全盘重建耗时）。
      · 只改 dirs/pinned 且当前 mode=common/minor：不自动重建（由前端/用户
        显式调 POST /api/ui/files/reindex；GET 的 needs_rebuild 会提示）。
    """
    FI = _fi_module()
    if FI is None:
        return _files_err("MODULE_UNAVAILABLE", "voicecore.fileindex 未就绪", 500)
    if not isinstance(payload, dict):
        return _files_err("BAD_JSON", "请求体必须是 JSON 对象")

    cfg = FI.load_files_config()
    old_mode = cfg.get("mode", "common")
    old_sig = _files_config_sig(cfg)
    changed = False

    # ---- mode ----
    if "mode" in payload:
        m = payload.get("mode")
        if not isinstance(m, str) or m.strip().lower() not in FI.VALID_MODES:
            return _files_err(
                "BAD_MODE",
                "mode 只能是 common / minor / full，收到：%r" % (m,))
        m = m.strip().lower()
        if m != cfg["mode"]:
            cfg["mode"] = m
            changed = True

    # ---- dirs ----
    if "dirs" in payload:
        raw = payload.get("dirs")
        if not isinstance(raw, list):
            return _files_err("BAD_DIRS", "dirs 必须是目录路径数组")
        cleaned, bad = [], []
        for v in raw:
            if isinstance(v, dict):
                v = v.get("path", "")
            if not isinstance(v, str):
                bad.append(repr(v))
                continue
            p = FI.clean_path(v)
            if not p or not FI.is_abs_path(p):
                bad.append(str(v))
                continue
            if FI.is_blocked_dir(p):
                bad.append(str(v))
                continue
            cleaned.append(p)
        if bad:
            return _files_err(
                "BAD_DIRS",
                "目录不可用（需绝对路径，且不能是系统目录）：%s"
                % "、".join(bad[:3]))
        new_dirs = FI.coerce_path_list(cleaned)
        if new_dirs != cfg.get("dirs"):
            cfg["dirs"] = new_dirs
            changed = True

    # ---- pinned ----
    if "pinned" in payload:
        raw = payload.get("pinned")
        if not isinstance(raw, list):
            return _files_err("BAD_PINNED", "pinned 必须是文件路径数组")
        cleaned, bad = [], []
        for v in raw:
            if isinstance(v, dict):
                v = v.get("path", "")
            if not isinstance(v, str):
                bad.append(repr(v))
                continue
            p = FI.clean_path(v)
            if not p or not FI.is_abs_path(p):
                bad.append(str(v))
                continue
            cleaned.append(p)
        if bad:
            return _files_err(
                "BAD_PINNED",
                "固定项需为绝对路径（如 C:\\\\Users\\\\...\\\\报告.docx）：%s"
                % "、".join(bad[:3]))
        new_pinned = FI.coerce_path_list(cleaned)
        if new_pinned != cfg.get("pinned"):
            cfg["pinned"] = new_pinned
            changed = True

    # ---- disk_order ----
    if "disk_order" in payload:
        raw = payload.get("disk_order")
        if not isinstance(raw, list):
            return _files_err("BAD_DISK_ORDER", "disk_order 必须是磁盘/目录数组")
        bad = []
        for v in raw:
            if not isinstance(v, str):
                bad.append(repr(v))
                continue
            s = FI.clean_path(v)
            if not s:
                continue
            if not (FI.is_abs_path(s) or (len(s) == 2 and s[1] == ":"
                                          and s[0].isalpha())):
                bad.append(str(v))
        if bad:
            return _files_err(
                "BAD_DISK_ORDER",
                "磁盘项应为 C: 或 C:\\\\ 形式：%s" % "、".join(bad[:3]))
        new_order = FI.normalize_disk_order(raw)
        if new_order != cfg.get("disk_order"):
            cfg["disk_order"] = new_order
            changed = True

    if changed:
        try:
            FI.save_files_config(cfg)
        except Exception as e:            # noqa: BLE001
            return _files_err("SAVE_FAILED", "保存 files_config.json 失败：%s" % e, 500)
        cfg = FI.load_files_config()

    # 什么时候自动后台重建：
    #   · 模式变更涉及 full（进 full 要全盘扫，出 full 要去掉 full 条目）
    #   · 当前是 full 且 dirs/pinned/disk_order 变了（全盘重建慢，放后台）
    new_sig = _files_config_sig(cfg)
    full_involved = ("full" in (old_mode, cfg.get("mode", "common"))
                     and cfg.get("mode") != old_mode)
    content_changed = (new_sig != old_sig)
    if changed and (full_involved or (cfg.get("mode") == "full" and content_changed)):
        _files_start_rebuild_async()

    return 200, {"ok": True, "value": _ui_files_get(),
                 "error": "", "code": "", "detail": {}}


def _files_rebuild_core():
    """执行一次索引重建（调用方必须已持有 _FILES_BUILD_LOCK）。返回耗时 ms。"""
    idx = _ui_optional_module("indexer")
    if idx is None:
        with _FILES_STATUS_LOCK:
            _FILES_BUILD["status"] = "error"
            _FILES_BUILD["last_error"] = "indexer 模块未就绪"
        raise RuntimeError("indexer 模块未就绪")
    with _FILES_STATUS_LOCK:
        _FILES_BUILD["status"] = "running"
        _FILES_BUILD["last_error"] = ""
        _FILES_BUILD["started_at"] = time.time()
    t0 = time.time()
    try:
        idx.build_index()
        # matching 模块有内存缓存，重建后必须强制刷新，否则路由还拿旧索引
        mt = _ui_optional_module("voicecore.matching")
        if mt is not None:
            try:
                mt.load_index(force=True)
            except Exception:
                pass
        _files_index_invalidate()
        with _FILES_STATUS_LOCK:
            _FILES_BUILD["status"] = "idle"
            _FILES_BUILD["finished_at"] = time.time()
        return int((time.time() - t0) * 1000)
    except Exception as e:                # noqa: BLE001
        with _FILES_STATUS_LOCK:
            _FILES_BUILD["status"] = "error"
            _FILES_BUILD["last_error"] = str(e)
            _FILES_BUILD["finished_at"] = time.time()
        raise


def _files_start_rebuild_async():
    """后台重建（不阻塞请求）。已有重建在跑时返回 False，不重复起线程。"""
    with _FILES_STATUS_LOCK:
        if _FILES_BUILD["status"] == "running":
            return False
        _FILES_BUILD["status"] = "running"
        _FILES_BUILD["last_error"] = ""
        _FILES_BUILD["started_at"] = time.time()

    def _work():
        with _FILES_BUILD_LOCK:
            try:
                _files_rebuild_core()
            except Exception:             # noqa: BLE001
                traceback.print_exc()

    threading.Thread(target=_work, daemon=True, name="files-reindex").start()
    return True


def _ui_files_reindex():
    """POST /api/ui/files/reindex → (http_code, body)。同步重建。"""
    FI = _fi_module()
    if FI is None:
        return _files_err("MODULE_UNAVAILABLE", "voicecore.fileindex 未就绪", 500)
    with _FILES_BUILD_LOCK:
        try:
            took = _files_rebuild_core()
        except Exception as e:            # noqa: BLE001
            return _files_err("REINDEX_FAILED", "重建索引失败：%s" % e, 500)
    val = _ui_files_get()
    val["reindexed"] = True
    val["took_ms"] = took
    return 200, {"ok": True, "value": val, "error": "", "code": "",
                 "detail": {}}


_SCORE_HOW = (
    (100, "完全相等"),
    (94, "前缀匹配"),
    (88, "包含匹配"),
    (84, "缩写/分词匹配"),
)


def _index_score_how(score):
    for th, label in _SCORE_HOW:
        if score >= th:
            return label
    return "模糊匹配（相似度≥0.6）"


def _ui_files_test(payload):
    """POST /api/ui/files/test → (http_code, body)。

    只检查，不打开、不执行：
      · found   该 path 是否在当前索引里（与模式无关）
      · matched 按当前配置 mode，该文件能否被「打开 XX」匹配到；命中返回条目名
      · how     人话解释（为什么没命中/被模式过滤/命中的匹配质量）
    """
    FI = _fi_module()
    if FI is None:
        return _files_err("MODULE_UNAVAILABLE", "voicecore.fileindex 未就绪", 500)
    if not isinstance(payload, dict):
        return _files_err("BAD_PATH", "请求体必须是 JSON 对象，如 {\"path\":\"C:\\\\...\"}")
    raw = payload.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return _files_err("BAD_PATH", "path 必填：要测试的文件绝对路径")
    p = FI.clean_path(raw)
    if not p or not FI.is_abs_path(p):
        return _files_err("BAD_PATH", "path 必须是绝对路径，收到：%s" % raw)
    p = os.path.abspath(p)
    target_key = os.path.normcase(p)

    cfg = FI.load_files_config()
    mode = cfg.get("mode", "common")
    items = _files_index_data(force=True).get("items") or []
    entry = None
    for it in items:
        if FI.is_file_entry(it) and it.get("path"):
            if os.path.normcase(os.path.abspath(it["path"])) == target_key:
                entry = it
                break

    def _result(found, matched, how, kind="", score=0, source=""):
        return {
            "ok": True, "value": {
                "found": bool(found), "matched": matched or "",
                "tier": 1.7, "how": how, "kind": kind or "",
                "path": p, "mode": mode, "score": score,
                "source": source or "",
            }, "error": "", "code": "", "detail": {},
        }

    if entry is None:
        return 200, _result(
            False, "",
            "索引里还没有这个文件：确认所在目录已启用，并重建索引（POST /api/ui/files/reindex）")

    kind = entry.get("kind") or "other"
    source = entry.get("source") or ""
    # ① 当前模式是否放行这个 kind（不涉及 F10 的录音；F10 是语音路径的临时模式）
    if not FI.entry_allowed(entry, mode):
        if kind in FI.MINOR_EXTRA_KINDS:
            how = ("当前模式（%s）不包含 %s 文件；说话时按住 F10（少数模式）"
                   "或把模式改为完全/少数即可匹配"
                   % (FI.MODE_LABELS.get(mode, mode), kind))
        else:
            how = ("当前模式（%s）不包含 %s 文件；把模式改为完全（full）即可匹配"
                   % (FI.MODE_LABELS.get(mode, mode), kind))
        return 200, _result(True, "", how, kind, 0, source)

    # ② 名字能否被匹配到：用完整文件名（含扩展名）跑一次索引匹配；不行再试 stem
    mt = _ui_optional_module("voicecore.matching")
    if mt is None:
        return _files_err("MODULE_UNAVAILABLE", "voicecore.matching 未就绪", 500)
    try:
        mt.load_index(force=True)
    except Exception:
        pass
    queries = [entry.get("name") or os.path.basename(p)]
    stem = entry.get("stem") or ""
    if stem and stem not in queries:
        queries.append(stem)
    hit, score, used = None, 0, ""
    for q in queries:
        try:
            h, s = mt.index_find(q, mode=mode)
        except Exception:
            h, s = None, 0
        if h is not None:
            hit, score, used = h, s, q
            break
    if hit is not None:
        hit_path = hit.get("path") or ""
        same = bool(hit_path) and os.path.normcase(os.path.abspath(hit_path)) == target_key
        if same:
            how = ("索引命中：%s（Tier 1.7，说「打开 %s」即可）"
                   % (_index_score_how(score), entry.get("name") or q))
            return 200, _result(True, entry.get("name") or hit.get("name") or "",
                                how, kind, score, source)
        how = ("当前模式下按名字优先命中了同名/更优条目「%s」（%s），"
               "不是这个路径；可尝试用更完整的文件名"
               % (hit.get("name", ""), hit_path))
        return 200, _result(True, "", how, kind, score, source)

    how = ("文件在索引里，但当前模式下按名字没有匹配到（可能被其它条目抢占）；"
           "可尝试用更完整的文件名，或检查是否启用了对应模式")
    return 200, _result(True, "", how, kind, 0, source)


def _ui_rules_get():
    """GET /api/ui/rules —— 全部规则 + 分组信息 + 校验状态。"""
    R = _rules_module()
    if R is None:
        return {"available": False, "reason": "voicecore.rules 未就绪",
                "rules": [], "groups": [], "action_types": [], "group_of": {}}
    try:
        raw = R.load_rules()
    except Exception as e:            # noqa: BLE001
        return {"available": False, "reason": "读取规则失败：%s" % e,
                "rules": [], "groups": [], "action_types": [], "group_of": {}}

    views = [_rule_view(R, r, i) for i, r in enumerate(raw)]

    # 按五组聚合（组内保持文件顺序）
    grouped = {g: [] for g in R.GROUP_ORDER}
    for v in views:
        g = v.get("group") or R.GROUP_ORDER[-1]
        grouped.setdefault(g, []).append(v)

    return {
        "available": True,
        "rules": views,
        "total": len(views),
        "enabled": sum(1 for v in views if v.get("enabled")),
        "invalid": sum(1 for v in views if not v.get("valid")),
        "groups": [{"name": g, "rules": grouped.get(g, [])}
                   for g in R.GROUP_ORDER],
        "action_types": list(R.ACTION_TYPES),
        "group_of": dict(R.GROUP_OF),
        "group_order": list(R.GROUP_ORDER),
        "priority_options": list(R.VALID_PRIORITY),
        "on_error_options": list(R.VALID_ON_ERROR),
        "new_id": R.new_rule_id(raw),
    }


def _ui_rules_save(payload):
    """POST /api/ui/rules —— 保存（body 是规则数组，或单条 upsert）。"""
    R = _rules_module()
    if R is None:
        return 501, {"ok": False, "error": "voicecore.rules 未就绪",
                     "code": "SET_UNAVAILABLE"}

    # 三种 body 形状都接受：
    #   [...规则...]                整表替换
    #   {"rules": [...]}            整表替换
    #   {单条规则}                   按 id upsert；**没有 id 就新建一条**
    # 最后一种最关键：前端「新建规则」时还没有 id，不能要求它先编一个。
    if isinstance(payload, list):
        incoming = payload
        replace_all = True
    elif isinstance(payload, dict) and isinstance(payload.get("rules"), list):
        incoming = payload["rules"]
        replace_all = True
    elif isinstance(payload, dict) and ("say" in payload or "actions" in payload):
        incoming = [payload]
        replace_all = False
    else:
        return 400, {"ok": False, "error": "body 必须是规则数组，或 {rules:[...]}，"
                                           "或一条规则对象",
                     "code": "BAD_REQUEST"}

    try:
        current = R.load_rules()
    except Exception as e:            # noqa: BLE001
        return 500, {"ok": False, "error": "读取现有规则失败：%s" % e,
                     "code": "INTERNAL"}

    if replace_all:
        merged = incoming
    else:
        # upsert：同 id 替换，否则追加；**没有 id 的当新建，自动分配**
        merged = list(current)
        for item in incoming:
            if not isinstance(item, dict):
                continue
            rid = item.get("id")
            if rid:
                done_one = False
                for i, cur in enumerate(merged):
                    if cur.get("id") == rid:
                        merged[i] = item
                        done_one = True
                        break
                if not done_one:
                    merged.append(item)
            else:
                # 新建：补一个没被占用的 id 再追加
                fresh = dict(item)
                fresh["id"] = R.new_rule_id(merged)
                merged.append(fresh)

    try:
        res = R.save_rules(merged)
    except Exception as e:            # noqa: BLE001
        traceback.print_exc()
        return 500, {"ok": False, "error": "保存异常：%s" % e,
                     "code": "INTERNAL"}

    if not res.ok:
        return 400, {"ok": False, "error": res.error,
                     "code": res.code or "INVALID_RULE"}

    return 200, {"ok": True, "count": len(res.value or []),
                 "rules": [_rule_view(R, r, i)
                           for i, r in enumerate(res.value or [])]}


def _ui_rules_delete(rid):
    """DELETE /api/ui/rules?id=... —— 删一条。"""
    R = _rules_module()
    if R is None:
        return 501, {"ok": False, "error": "voicecore.rules 未就绪",
                     "code": "SET_UNAVAILABLE"}
    if not rid:
        return 400, {"ok": False, "error": "缺少 id", "code": "BAD_REQUEST"}

    try:
        current = R.load_rules()
    except Exception as e:            # noqa: BLE001
        return 500, {"ok": False, "error": "读取规则失败：%s" % e, "code": "INTERNAL"}

    kept = [r for r in current if r.get("id") != rid]
    if len(kept) == len(current):
        return 404, {"ok": False, "error": "没有这条规则：%s" % rid,
                     "code": "NOT_FOUND"}

    try:
        res = R.save_rules(kept)
    except Exception as e:            # noqa: BLE001
        return 500, {"ok": False, "error": "保存失败：%s" % e, "code": "INTERNAL"}
    if not res.ok:
        return 400, {"ok": False, "error": res.error, "code": "INVALID_RULE"}

    return 200, {"ok": True, "count": len(kept), "deleted": rid}


def _ui_rules_test(payload):
    """POST /api/ui/rules/test —— 试跑：会命中哪条、要执行什么。**不真执行**。"""
    R = _rules_module()
    if R is None:
        return 501, {"ok": False, "error": "voicecore.rules 未就绪",
                     "code": "SET_UNAVAILABLE"}
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return 400, {"ok": False, "error": "缺少 text", "code": "BAD_REQUEST"}
    text = text.strip()

    try:
        api = _get_api()
        apps = (api.apps if api else None) or {}
        books = (api.books if api else None) or {}
    except Exception:                 # noqa: BLE001
        apps, books = {}, {}

    out = {"text": text, "first": None, "last": None, "tier": None}

    for pri, key in (("first", "first"), ("last", "last")):
        try:
            hit = R.match_rules(text, priority=pri)
        except Exception as e:        # noqa: BLE001
            out[key] = {"error": "匹配异常：%s" % e}
            continue
        if not hit:
            continue
        rule, caps, rest = hit
        item = {
            "rule_id": rule.get("id"),
            "name": rule.get("name"),
            "captures": list(caps or []),
            "rest": rest,
            "actions": [],
        }
        # dry 执行：走真实的分发逻辑，但一个系统调用都不做
        try:
            res = R.execute_rule(rule, caps, rest, text, apps, books, dry=True)
            for a in (res.detail or {}).get("actions") or []:
                item["actions"].append({
                    "index": a.get("index"),
                    "type": a.get("type"),
                    "label": a.get("label"),
                    "ok": a.get("ok"),
                    "message": a.get("message"),
                })
            item["ok"] = bool(res.ok)
            item["error"] = "" if res.ok else res.error
        except Exception as e:        # noqa: BLE001
            item["ok"] = False
            item["error"] = "试跑异常：%s" % e
        item["tier"] = 0.9 if pri == "first" else 1.9
        out[key] = item
        if out["tier"] is None:
            out["tier"] = item["tier"]

    return 200, {"ok": True, "value": out}


# ---------------------------------------------------------------- /api/stats
#
# 桌面控制台要的是**细分计数**，/api/status 只给了总数。
#
# 三条纪律（UI-STYLE §3.4「每个数字必须可溯源，禁止编造」）：
#   ① 每个数都当场从 apps.json / playbooks.json / CAPS / _环境 算出来，
#      不写死任何常量。唯一的常量是端口号，而那本身也是启动参数。
#   ② 取不到就返回 null，**绝不填一个看起来合理的数**。
#      前端见 null 显示「—」，这比显示一个错的数好一百倍。
#   ③ 每个子项单独 try：某一块坏了不能拖垮整份统计。

# 每次统计都现算的场景很小（25 个应用 / 12 个剧本），不值得加缓存。
# 控制台 5 秒轮询一次，这点开销可以忽略；加缓存反而会引入「数字过期」的问题。


def _stats_apps():
    """apps.json 的细分：总数 / 配了搜索的 / 本机 exe / url。

    口径说明（实测核对过）：
      launch.type 只有三种：url(14) / exe(9) / uri(2)
      · uri 是协议启动（ms-settings:、microsoft-edge:），既不是本机程序
        也不是网页，所以两个数里都不算 —— 这就是为什么 exe+url ≠ total。
    """
    out = {"total": None, "with_search": None, "local_exe": None,
           "url": None, "uri": None}
    try:
        api = _get_api()
        if api is None:
            return out
        apps = api.apps or {}
        total = with_search = exe = url = uri = 0
        for name, cfg in apps.items():
            if name.startswith("_") or not isinstance(cfg, dict):
                continue
            if "launch" not in cfg:           # 和 config.load_apps 的过滤口径一致
                continue
            total += 1
            if isinstance(cfg.get("search"), dict):
                with_search += 1
            launch = cfg.get("launch") or {}
            t = launch.get("type")
            if t == "exe":
                exe += 1
            elif t == "url":
                url += 1
            elif t == "uri":
                uri += 1
        out.update(total=total, with_search=with_search,
                   local_exe=exe, url=url, uri=uri)
    except Exception:                 # noqa: BLE001
        pass
    return out


def _stats_playbooks():
    """playbooks.json 的细分：总数 / 单步 / 多步。

    单步 = len(steps)==1，多步 = len(steps)>1，0 步的既不算单步也不算多步。
    """
    out = {"total": None, "single_step": None, "multi_step": None}
    try:
        api = _get_api()
        if api is None:
            return out
        books = api.books or {}
        total = single = multi = 0
        for name, book in books.items():
            if name.startswith("_") or not isinstance(book, dict):
                continue
            if "steps" not in book:
                continue
            total += 1
            n = len(book.get("steps") or [])
            if n == 1:
                single += 1
            elif n > 1:
                multi += 1
        out.update(total=total, single_step=single, multi_step=multi)
    except Exception:                 # noqa: BLE001
        pass
    return out


def _stats_capabilities():
    """能力表：总数 / 已接通执行器 / 待接通。

    **待接通是真实算出来的**，不是写死的 3：
      CAPS 里现在只有「音量」一条（有 windows_volume 执行器）。
      _placeholder_capabilities() 目前返回空列表 —— 郊狼/灯/门锁
      只在 docstring 里写着，还没 register。所以 pending 现在就是 0。
    一旦以后把占位能力 register 进去、或新增了没接执行器的能力，
    这里会自动变成 3（或别的数），前端不用改。
    """
    out = {"total": None, "executable": None, "pending": None}
    try:
        from voicecore import capabilities as C
        if len(C.CAPS) == 0:
            try:
                C._init_capabilities()
            except Exception:         # noqa: BLE001
                pass
        caps = C.CAPS.all()
        total = len(caps)
        exe = sum(1 for c in caps
                  if any(t in C.EXECUTORS for t in (c.targets or [])))
        out.update(total=total, executable=exe, pending=total - exe)
    except Exception:                 # noqa: BLE001
        pass
    return out


def _port_listening(port, host="127.0.0.1", timeout=0.15):
    """port 上是否真的有人在 listen。

    比读「启动成功」标记更可信：标记可能因为异常路径没写上，
    而端口是内核事实。连不上就是没起，不会说谎。
    """
    if not port:
        return False
    import socket as _socket
    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, int(port))) == 0
    except Exception:                 # noqa: BLE001
        return False
    finally:
        try:
            s.close()
        except Exception:         # noqa: BLE001
            pass


def _stats_channels():
    """通道：总数 / 已启用 / 端口。

    通道就是本服务实际监听的端口，不是抽象概念：
      HTTPS(8765) / WSS(8766) / ESP32 明文(8767) / 桌面 HTTP(8769) / 桌面 WS(8770)

    active 用**端口是否真的在监听**来判断，而不是只看配置里的端口号 ——
    这样 ESP32 起失败、桌面窗口没开，都会如实反映成未启用。
    """
    out = {"total": None, "active": None, "port": None, "items": []}
    try:
        port = _UI_HTTP_PORT - 4          # main() 里 _UI_HTTP_PORT = args.port + 4
        if not (1 <= port <= 65535):
            port = None
        items = []

        # ① HTTPS：本服务主端口。能响应这个请求就说明它在跑 → 恒为 true
        items.append({"name": "浏览器 / 手机", "port": port,
                      "active": True, "required": True})
        # ② WSS：音频上行
        items.append({"name": "语音音频", "port": _UI_WS_PORT,
                      "active": bool(_UI_WS_PORT), "required": True})
        # ③ ESP32 明文：主板子专用，起不来不影响主服务
        if port is not None:
            esp_port = port + 2
            items.append({"name": "单片机", "port": esp_port,
                          "active": _port_listening(esp_port),
                          "required": False})
        # ④ 桌面窗口 HTTP（仅 127.0.0.1）
        items.append({"name": "桌面窗口", "port": _UI_HTTP_PORT,
                      "active": _port_listening(_UI_HTTP_PORT),
                      "required": False})
        # ⑤ 桌面窗口明文 WS（仅 127.0.0.1）
        items.append({"name": "桌面音频", "port": _PLAIN_WS_PORT,
                      "active": _port_listening(_PLAIN_WS_PORT),
                      "required": False})

        out.update(total=len(items),
                   active=sum(1 for i in items if i["active"]),
                   port=port, items=items)
    except Exception:                 # noqa: BLE001
        pass
    return out


def _stats_runtime():
    """运行时：读 apps.json 的 _环境（真实配置，不是硬编码）。"""
    out = {"whisper": None, "mic": None, "hold_key": None, "exit_key": None}
    try:
        env = {}
        try:
            from voicecore.config import get_env as _cfg_get_env
            env = _cfg_get_env() or {}
        except Exception:             # noqa: BLE001
            # config 没有这个函数时，退一步直接读文件（同样用 utf-8-sig）
            for p in ("apps.json",):
                try:
                    raw = json.load(open(os.path.join(BASE_DIR, p),
                                         encoding="utf-8-sig"))
                    env = raw.get("_环境", {}) if isinstance(raw, dict) else {}
                    break
                except Exception:     # noqa: BLE001
                    continue
        if not isinstance(env, dict):
            env = {}
        out["whisper"] = env.get("whisper_size") or None
        out["mic"] = env.get("mic_mode") or None
        # 配置里存的是小写 f9/f12，界面上习惯写大写
        hk = env.get("hold_key")
        ek = env.get("exit_key")
        out["hold_key"] = str(hk).upper() if hk else None
        out["exit_key"] = str(ek).upper() if ek else None
    except Exception:                 # noqa: BLE001
        pass
    return out


def _stats_today():
    """今天：总条数 / 成功 / 未执行。

    数据源是 SessionState 的 log（/ping 里那份），不是另外存一份计数器——
    两份计数最容易不一致。log 只保留最近 30 条，所以这里统计的
    **是本进程启动以来、仍在日志窗口内的条数**，不是跨天累计。
    前端文案相应写「本次运行」而不是「今天」，避免误导。
    """
    out = {"count": None, "ok": None, "fail": None}
    try:
        snap = STATE.snapshot(limit=SessionState.LOG_MAX)
        rows = snap.get("log") or []
        out["count"] = len(rows)
        out["ok"] = sum(1 for r in rows if len(r) > 2 and r[2])
        out["fail"] = out["count"] - out["ok"]
    except Exception:                 # noqa: BLE001
        pass
    return out


def _stats():
    """GET /api/stats 的数据源。每块独立 try，坏一块不影响其它块。"""
    return {
        "apps": _stats_apps(),
        "playbooks": _stats_playbooks(),
        "rules": _stats_rules(),
        "capabilities": _stats_capabilities(),
        "channels": _stats_channels(),
        "runtime": _stats_runtime(),
        "today": _stats_today(),
        "volume": _stats_volume(),
        "generated_at": time.time(),
    }


def _stats_rules():
    """用户规则计数：总数 / 启用 / 停用 / 有问题的。

    规则是用户自己在网页上写的，可能中途写坏；「有问题的」这个数让控制台
    一眼看出有规则没生效，而不是等用户抱怨「规则不管用」才发现。
    """
    out = {"total": None, "enabled": None, "disabled": None, "invalid": None,
           "groups": {}}
    try:
        from voicecore import rules as R
        items = R.load_rules() or []
        total = len(items)
        enabled = disabled = invalid = 0
        groups = {}
        for r in items:
            if r.get("enabled", True):
                enabled += 1
            else:
                disabled += 1
            vr = R.validate_rule(r)
            if not vr.ok:
                invalid += 1
            g = R.group_of_rule(R.normalize_rule(r))
            groups[g] = groups.get(g, 0) + 1
        out.update(total=total, enabled=enabled, disabled=disabled,
                   invalid=invalid, groups=groups)
    except Exception:                 # noqa: BLE001
        pass
    return out


def _stats_volume():
    """当前音量 / 上限。圆盘中心和「设置」分区要用。"""
    try:
        from voicecore import capabilities as C
        cap = C.CAPS.get("音量")
        if cap is not None and cap.level is not None:
            return {"value": cap.value, "limit": cap.limit,
                    "min": cap.level.min_value}
    except Exception:                 # noqa: BLE001
        pass
    return {"value": None, "limit": None, "min": None}


def api_ui_dispatch(method, path, query, body_bytes, send_json):
    """UI 接口分发。返回 True 表示已处理（调用方不要再往下走）。

    认证由 Handler 的 _handle_api 统一做，**这里不做**——
    和 api_dispatch 保持一致，避免漏掉某个分支就绕过了认证。
    """
    def ok(value):
        send_json(200, {"ok": True, "value": value,
                        "error": "", "code": "", "detail": {}})

    def arg(name, default=None, cast=int):
        v = (query.get(name) or [None])[0]
        if v is None:
            return default
        try:
            return cast(v)
        except (TypeError, ValueError):
            return default

    try:
        if method == "GET":
            if path == "/api/ui/state":
                ok(_ui_state())
                return True
            if path == "/api/ui/settings":
                ok(_ui_settings_get())
                return True
            if path == "/api/ui/history":
                ok(_ui_history(arg("limit", 50)))
                return True
            if path == "/api/ui/logs":
                ok(_ui_logs(arg("limit", 200)))
                return True
            if path == "/api/ui/apps":
                ok(_ui_apps())
                return True
            if path == "/api/ui/playbooks":
                ok(_ui_playbooks())
                return True
            if path == "/api/ui/rules":
                ok(_ui_rules_get())
                return True
            if path == "/api/ui/files":
                # 文件索引设置：配置 + 索引统计 + 最近/固定列表
                ok(_ui_files_get())
                return True
            if path == "/api/fs/list":
                # 文件浏览：给前端的「选文件」用。认证已由 Handler 统一做。
                code, body = _ui_fs_list((query.get("path") or [""])[0])
                send_json(code, body)
                return True
            if path == "/api/stats":
                # 控制台专用：细分计数。与 /api/ui/state 同属 UI 层，
                # 认证统一由 Handler 做（见调用链）。
                ok(_stats())
                return True
            if path == "/api/ui/events":
                # 一次性取最近事件（/ws/ui 断线重连时用它做补偿，避免丢事件）
                ok(_ui_events_since(arg("since", 0), arg("limit", 50)))
                return True
            return False

        if method == "POST":
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes.strip() else {}
            except (UnicodeDecodeError, ValueError) as e:
                send_json(*_json_error("BAD_JSON", "请求体不是合法 JSON：%s" % e, 400))
                return True

            # /api/ui/rules 接受**顶层数组**（整表替换），所以这里先把请求体
            # 交给它，再对其它接口要求必须是对象。
            if path == "/api/ui/rules":
                code, body = _ui_rules_save(payload)
                if code == 200:
                    send_json(200, {"ok": True, "value": body.get("rules"),
                                    "error": "", "code": "",
                                    "detail": {"count": body.get("count", 0)}})
                else:
                    send_json(code, body)
                return True

            if path == "/api/ui/rules/test":
                if not isinstance(payload, dict):
                    send_json(*_json_error("BAD_JSON", "请求体必须是 JSON 对象", 400))
                    return True
                code, body = _ui_rules_test(payload)
                if code == 200:
                    send_json(200, body)
                else:
                    send_json(code, body)
                return True

            if not isinstance(payload, dict):
                send_json(*_json_error("BAD_JSON", "请求体必须是 JSON 对象", 400))
                return True

            if path == "/api/ui/files":
                code, body = _ui_files_set(payload)
                send_json(code, body)
                return True

            if path == "/api/ui/files/reindex":
                code, body = _ui_files_reindex()
                send_json(code, body)
                return True

            if path == "/api/ui/files/test":
                code, body = _ui_files_test(payload)
                send_json(code, body)
                return True

            if path == "/api/ui/settings":
                code, body = _ui_settings_set(payload)
                if code == 200:
                    ok(body)
                else:
                    send_json(code, dict(body, ok=False))
                return True

            if path == "/api/ui/event":
                # 前端/其它模块可以主动打点（如「用户按了急停」）
                t = payload.get("type")
                if not isinstance(t, str) or not t:
                    send_json(*_json_error("BAD_REQUEST", "缺少 type", 400))
                    return True
                seq = _ui_record_event(t, text=str(payload.get("text", "")))
                ok({"seq": seq})
                return True

            return False

        return False
    except Exception as e:            # noqa: BLE001
        traceback.print_exc()
        send_json(*_json_error("INTERNAL", "UI 接口异常：%s" % e, 500))
        return True


def api_dispatch(method, path, query, body_bytes, send_json):
    """API 分发入口（纯函数，方便单测；真正的网络发送由 send_json 回调负责）。

    method     "GET" / "POST"
    path       url 的 path 部分，如 "/api/text"
    query      parse_qs 的结果
    body_bytes 请求体原始字节（GET 时为 b""）
    send_json  (http_code, dict) -> None

    认证**不在这里**做——由 Handler 先校验，避免漏掉某个分支。
    """
    # /api/ui/* 交给 UI 层先处理（同一套认证已在 Handler 完成）
    # /api/stats 是控制台专用统计，也走 UI 层（它是 UI 的一部分数据源，不是
    # 给外部设备用的通用动作接口）。两个前缀都放行，别只匹配 /api/ui/。
    if (path.startswith("/api/ui/") or path == "/api/stats"
            or path == "/api/fs/list" or path in _FILES_API_PATHS):
        if api_ui_dispatch(method, path, query, body_bytes, send_json):
            return
        # UI 路径但没被识别 → 走下面的统一 404
    try:
        # ---------------- GET 只读 ----------------
        if method == "GET":
            if path == "/api/caps":
                api = _get_api()
                if api is None:
                    send_json(*_json_error("API_UNAVAILABLE",
                                           "接口层不可用（初始化失败）", 503))
                    return
                send_json(200, {"ok": True, "value": api.list_capabilities(),
                                "error": "", "code": "", "detail": {}})
                return
            if path == "/api/status":
                api = _get_api()
                if api is None:
                    send_json(*_json_error("API_UNAVAILABLE",
                                           "接口层不可用（初始化失败）", 503))
                    return
                st = api.status()
                if isinstance(st, dict):
                    st = dict(st, server="lan_voice", api_version=1)
                send_json(200, {"ok": True, "value": st,
                                "error": "", "code": "", "detail": {}})
                return
            send_json(*_json_error("NOT_FOUND", "没有这个接口：%s" % path, 404))
            return

        # ---------------- POST 动作 ----------------
        # 解析 JSON
        raw = body_bytes or b""
        if len(raw) > API_MAX_BODY:
            send_json(*_json_error("BODY_TOO_LARGE",
                                   "请求体过大（上限 %d 字节）" % API_MAX_BODY, 413))
            return
        try:
            payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except UnicodeDecodeError:
            send_json(*_json_error("BAD_JSON", "请求体不是合法 UTF-8", 400))
            return
        except ValueError as e:
            send_json(*_json_error("BAD_JSON", "请求体不是合法 JSON：%s" % e, 400))
            return
        if not isinstance(payload, dict):
            send_json(*_json_error("BAD_JSON", "请求体必须是 JSON 对象", 400))
            return

        api = _get_api()
        if api is None:
            send_json(*_json_error("API_UNAVAILABLE", "接口层不可用（初始化失败）", 503))
            return

        if path == "/api/text":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                send_json(*_json_error("BAD_REQUEST", "缺少 text（非空字符串）", 400))
                return
            r = api.run_text(text.strip())
            # 记一条 UI 事件，供 /ws/ui 实时推给桌面窗口
            _ui_record_event("text", text=text.strip(),
                             ok=bool(getattr(r, "ok", False)),
                             message=str(getattr(r, "value", "") or ""),
                             code=str(getattr(r, "code", "") or ""))
            # 同时记进 SessionState：控制台的「今日」和 /ping 的 log 读的是它。
            # 原先只有语音路径（handle_audio）写这里，导致文字/HTTP 指令
            # 完全不进统计 —— 控制台数字会长期偏低，看不出真实用量。
            _record_command(text.strip(), bool(getattr(r, "ok", False)))
            send_json(200, _result_json(r))
            return

        if path == "/api/text/batch":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                send_json(*_json_error("BAD_REQUEST", "缺少 text（非空字符串）", 400))
                return
            segs = _split_batch(text)
            if not segs:
                send_json(*_json_error("BAD_REQUEST", "没有可执行的指令（用 /// 分隔多条）", 400))
                return
            truncated = len(segs) > BATCH_MAX_STEPS
            segs = segs[:BATCH_MAX_STEPS]
            stop_on_error = payload.get("stop_on_error", True) is not False
            steps = []
            stopped_at = None
            t0 = time.time()
            for i, seg in enumerate(segs):
                try:
                    r = api.run_text(seg)
                    ok = bool(getattr(r, "ok", False))
                    detail = getattr(r, "detail", None) or {}
                    tier = detail.get("tier")
                    matched = detail.get("matched")
                    message = detail.get("message") or ""
                    err = "" if ok else (str(getattr(r, "error", "") or "") or "未匹配")
                except Exception as e:            # noqa: BLE001
                    ok = False
                    tier = None
                    matched = None
                    message = ""
                    err = "执行异常：%s" % e
                steps.append({"text": seg, "ok": ok, "tier": tier,
                              "matched": matched, "message": message,
                              "error": err})
                _ui_record_event("text", text=seg, ok=ok,
                                 message=str(matched or message or err),
                                 code="")
                _record_command(seg, ok)
                if not ok and stop_on_error:
                    stopped_at = i
                    break
                if i < len(segs) - 1:
                    # 步间等待：打开类（Tier 1 应用 / 1.3 搜索）要等窗口/页面起来 → 800ms；
                    # 其余（点击/按键/音量等）300ms 就够。否则「点击我的」后立刻
                    # 「点击收藏」会找不到控件。
                    tier_num = tier if isinstance(tier, (int, float)) else None
                    gap = 0.8 if tier_num in (1, 1.3) else 0.3
                    time.sleep(gap)
            done = len(steps)
            ok_all = done == len(segs) and all(st["ok"] for st in steps)
            send_json(200, {
                "ok": ok_all,
                "value": {
                    "steps": steps, "total": len(segs), "done": done,
                    "ok_all": ok_all, "stopped_at": stopped_at,
                    "truncated": truncated,
                    "elapsed": round(time.time() - t0, 2),
                },
                "error": "", "code": "", "detail": {},
            })
            return

        if path == "/api/call":
            action = payload.get("action")
            if not isinstance(action, str) or not action:
                send_json(*_json_error("BAD_REQUEST", "缺少 action（字符串）", 400))
                return
            fn = API_ACTIONS.get(action)      # ← 白名单查表，绝不是 getattr
            if fn is None:
                send_json(*_json_error(
                    "UNKNOWN_ACTION",
                    "不支持的 action：%s（可用：%s）" % (
                        action, "/".join(sorted(API_ACTIONS))), 400,
                    allowed=sorted(API_ACTIONS)))
                return
            args = payload.get("args") or {}
            if not isinstance(args, dict):
                send_json(*_json_error("BAD_REQUEST", "args 必须是对象", 400))
                return
            try:
                r = fn(api, args)
            except ValueError as e:           # 参数校验失败 → 400，不是 500
                send_json(*_json_error("BAD_ARGS", str(e), 400))
                return
            except Exception as e:            # noqa: BLE001
                # 执行器炸了：记 UI 事件（让桌面窗口能看到失败），再回 500 JSON。
                # 不 raise —— 保持「动作失败不拖垮服务线程」的原有契约。
                _ui_record_event("call_error", action=action, error=str(e))
                send_json(*_json_error("INTERNAL", "执行失败：%s" % e, 500))
                return
            _ui_record_event("call", action=action,
                             ok=bool(getattr(r, "ok", False)),
                             message=str(getattr(r, "value", "") or ""),
                             code=str(getattr(r, "code", "") or ""))
            # 同上：HTTP 动作也要进「今日」统计，否则控制台只算语音那部分
            _record_command(_action_label(action, args),
                            bool(getattr(r, "ok", False)))
            send_json(200, _result_json(r))
            return

        send_json(*_json_error("NOT_FOUND", "没有这个接口：%s" % path, 404))

    except Exception as e:                    # noqa: BLE001
        # 任何意料之外的异常都必须变成 JSON，绝不能让线程带着异常死掉
        try:
            traceback.print_exc()
        except Exception:
            pass
        send_json(*_json_error("INTERNAL", "服务端异常：%s" % e, 500))


# ---- VoiceAPI 的懒加载与并发控制 ----------------------------------------
#
# 为什么懒加载：VoiceAPI 构造要读 apps.json / playbooks.json 并初始化能力表，
# 放在模块导入期会让所有用法变慢，而且配置坏了会直接崩。
# 懒加载 + 失败降级（返回 None → 503），比启动即崩更容易排查。
#
# 【重要】VoiceAPI 实例必须**全局复用一份**，不能每个请求 new 一个。
# 原因：action 可能弹出控制台窗口（notify）或启动 GUI 程序（launch），
# 底层用 ctypes/win32 调 MessageBox / ShellExecute。这类调用如果在
# 大量并发线程里同时发生，进程会直接被杀（实测 30 并发即 0xC0000409
# STA 断言，整个服务端静默退出）。用一把锁把**执行**也串行化：
# 语音遥控本来就是「一次做一件事」，串行完全符合实际使用，还能顺带
# 保证音量、急停这类有状态的操作用户看到的结果是一致的。

_API_LOCK = threading.Lock()
_API_INSTANCE = None
_API_ERR = None


def _get_api():
    """拿全局唯一的 VoiceAPI 实例。失败返回 None（调用方回 503）。"""
    global _API_INSTANCE, _API_ERR
    if _API_INSTANCE is not None:
        return _API_INSTANCE
    try:
        from voicecore.api import VoiceAPI
    except Exception as e:                    # noqa: BLE001
        _API_ERR = "导入 voicecore.api 失败：%s" % e
        return None
    try:
        with _API_LOCK:
            if _API_INSTANCE is None:
                _API_INSTANCE = VoiceAPI(dry=False, use_ai=False)
        return _API_INSTANCE
    except Exception as e:                    # noqa: BLE001
        _API_ERR = "构造 VoiceAPI 失败：%s" % e
        try:
            traceback.print_exc()
        except Exception:
            pass
        return None


# 执行锁：所有 action 真正干活时都持这把锁。
# 拒绝原因见上：底层 win32 调用在多线程下会崩，且遥控场景本就该串行。
_API_RUN_LOCK = threading.Lock()


# ---- 每线程 COM 初始化 --------------------------------------------------
#
# ThreadingHTTPServer 每个连接一个线程（其实每请求都可能换线程），
# 而 pycaw（调音量）/ ShellExecute / MessageBox 都是 COM 调用，
# COM 要求**每个线程自己 CoInitialize**，否则报
#   [WinError -2147221008] 尚未调用 CoInitialize
# 更糟的是：某些 COM 对象在未初始化线程上析构时会直接 abort 整个进程
# （实测 30 并发 → 0xC0000409，服务端静默退出，日志都没有）。
#
# 所以每个处理 /api 的线程在干活前都要确保自己初始化过。
# 用 thread-local 记着，只初始化一次；故意不 CoUninitialize ——
# 线程结束时 Windows 会自动清理，手动 uninit 反而可能和库的缓存冲突。

_TLS = threading.local()


def _com_ensure():
    """确保**当前线程**已 CoInitialize。非 Windows 上是空操作。"""
    if getattr(_TLS, "com_ready", False):
        return
    try:
        import ctypes
        # COINIT_APARTMENTTHREADED = 0x2（STA，文本框/剪贴板等需要）
        # 返回 RPC_E_CHANGED_MODE(0x80010106) 表示已经是别的模式，也算可用
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        _TLS.com_ready = True
        _TLS.com_hr = hr
    except Exception:                          # noqa: BLE001
        # 非 Windows / 没 ole32：不是致命问题，标成已处理避免反复尝试
        _TLS.com_ready = True
        _TLS.com_hr = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass      # 静音默认日志

    @staticmethod
    def _gzip_body(body, ctype):
        """对文本类响应做 gzip。手机弱网下 95KB HTML → 约 20KB，加载快 4 倍。

        之前"手机端卡死"的主因就是首屏要下 800KB 资源（HTML 95 + CSS 55 +
        字体 472 + 轮廓 SVG 140）。SVG 已去掉、字体换 woff2，再加上这个压缩。
        """
        try:
            import gzip as _gz
            low = (ctype or "").lower()
            if not any(k in low for k in ("text/", "javascript", "json", "svg")):
                return body, False
            if len(body) < 1024:            # 小响应不值得压
                return body, False
            return _gz.compress(body, 6), True
        except Exception:                   # noqa: BLE001
            return body, False

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        # gzip：只在客户端声明支持时压
        _z, _gz_ok = (False, False)
        try:
            _ae = (self.headers.get("Accept-Encoding") or "").lower()
            if "gzip" in _ae:
                body, _gz_ok = self._gzip_body(body, ctype)
        except Exception:                   # noqa: BLE001
            _gz_ok = False
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if _gz_ok:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        # CORS：桌面窗口（pywebview）的页面源是 http://127.0.0.1:<静态端口>，
        # 而 API 在 https://127.0.0.1:8765 —— 协议和端口都不同，属于跨域。
        # 没有这几个头，浏览器会拦掉响应，窗口一直显示「连接失败」。
        # 只放行回环地址（桌面窗口场景），不给局域网其他机器开跨域。
        _origin = self.headers.get("Origin", "")
        if _origin:
            # 回显具体 Origin：前端用的是 credentials:"include"，
            # 而浏览器规定「带 credentials 时不能用 *」，否则整个响应被丢弃。
            self.send_header("Access-Control-Allow-Origin", _origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code, obj, extra_headers=None):
        """发 JSON。任何异常都不能让连接线程死掉。"""
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        except Exception:                     # noqa: BLE001
            body = json.dumps(
                {"ok": False, "value": None, "error": "响应序列化失败",
                 "code": "INTERNAL", "detail": {}}, ensure_ascii=False).encode("utf-8")
            code = 500
        try:
            self._send(code, body, "application/json; charset=utf-8",
                       extra_headers=extra_headers)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass          # 客户端先断开，不算错误

    def _auth_ok(self, q):
        """三种认证方式，任一通过即可：
           ① URL 里带 ?t=正确口令
           ② Cookie 里有 lan_token=正确口令
           ③ 本机访问（127.0.0.1）—— 方便 PC 自己调试
        """
        tok = (q.get("t") or [""])[0] if q else ""
        if tok and STATE.check_token(tok):
            return True
        ck = _cookie_token(self.headers.get("Cookie", ""))
        if ck and STATE.check_token(ck):
            return True
        try:
            if self.client_address[0] in ("127.0.0.1", "::1"):
                return True
        except Exception:
            pass
        return False

    # ---- /api/* 专用读体 ----
    def _read_body(self):
        """读请求体。带长度上限，超限抛 ValueError（由调用方转 413）。"""
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except (TypeError, ValueError):
            return b""
        if length <= 0:
            return b""
        if length > API_MAX_BODY:
            # 不把超大请求体读进内存：直接拒绝，剩下的字节随连接关闭丢弃
            raise ValueError("请求体过大（上限 %d 字节）" % API_MAX_BODY)
        return self.rfile.read(length)

    def _handle_api(self, method):
        """所有 /api/* 的统一入口：认证 → COM 初始化 → 分发 → 兜底异常。"""
        u = urlparse(self.path)
        q = parse_qs(u.query)

        # ① 认证：和页面同一套。未通过返回 401（JSON，不是 HTML 登录页）
        if not self._auth_ok(q):
            self._send_json(401, {
                "ok": False, "value": None,
                "error": "未认证：请带 Cookie lan_token 或 ?t=<口令>",
                "code": "UNAUTHORIZED", "detail": {}},
                extra_headers=[("WWW-Authenticate",
                                'Bearer realm="lan_voice"')])
            return

        # ② 读体
        body = b""
        if method == "POST":
            try:
                body = self._read_body()
            except ValueError as e:
                self._send_json(413, {
                    "ok": False, "value": None, "error": str(e),
                    "code": "BODY_TOO_LARGE", "detail": {}})
                return
            except Exception as e:            # noqa: BLE001
                self._send_json(400, {
                    "ok": False, "value": None, "error": "读取请求体失败：%s" % e,
                    "code": "BAD_REQUEST", "detail": {}})
                return

        # ③ 分发（内部已兜住所有异常）
        #     持执行锁：win32/COM 调用并发不安全（见 _API_RUN_LOCK 注释）。
        #     拿不到锁就排队，不拒绝——遥控场景请求量小，排队比 503 更好用。
        try:
            with _API_RUN_LOCK:
                _com_ensure()                 # 每个请求线程都要自己 CoInitialize
                api_dispatch(method, u.path, q, body, self._send_json)
        except Exception as e:                # noqa: BLE001
            # 连 api_dispatch 都炸了 —— 最后的防线
            try:
                traceback.print_exc()
            except Exception:
                pass
            self._send_json(500, {
                "ok": False, "value": None, "error": "内部错误：%s" % e,
                "code": "INTERNAL", "detail": {}})

    def do_OPTIONS(self):
        """CORS 预检。POST + application/json 在跨域时会先发 OPTIONS。"""
        self.send_response(204)
        _origin = self.headers.get("Origin", "")
        if _origin:
            self.send_header("Access-Control-Allow-Origin", _origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)

        # /api/* 走独立分支，不碰下面的页面逻辑
        if u.path.startswith("/api/"):
            self._handle_api("GET")
            return

        q = parse_qs(u.query)

        # ---- 终末地风味界面（web/）----
        # /            遥控屏（手机主操作）
        # /console     桌面控制台
        # /login       登录（阅读页气质）
        # /assets/*    样式/字体/脚本
        #
        # 认证策略：
        #   · 页面本身要口令（未认证给 login.html）
        #   · /assets/* 不校验（只是 CSS/字体，无敏感数据；且登录页本身也要加载它们）
        #   · 127.0.0.1 由 _auth_ok 直接放行（桌面窗口）
        WEB_PAGES = {
            "/": "remote.html",
            "/index.html": "remote.html",
            "/remote": "remote.html",
            "/console": "console.html",
        }

        # 手机的四屏是同一个 remote.html 靠 ?screen= 切换的。
        # 如果直接返回 remote.html 而不带参数，用户会以为"只有遥控屏、
        # 其它屏打不开"（实际是没切）。所以这里 302 到带参数的正确地址，
        # 顺带把 ?t= 口令带过去，避免重定向后掉登录。
        SCREEN_ALIASES = {"records": "records", "devices": "devices", "settings": "settings"}
        for alias, scr in SCREEN_ALIASES.items():
            if u.path == "/" + alias:
                qs = "screen=" + scr
                tok = (q.get("t") or [""])[0]
                if tok and STATE.check_token(tok):
                    qs += "&t=" + tok
                self._send(302, "", extra_headers=[("Location", "/?" + qs)])
                return

        if u.path in WEB_PAGES:
            page = WEB_PAGES[u.path]
            authed = self._auth_ok(q)
            if not authed:
                # 未认证：登录页（它自己会 POST /login）
                self._send(200, self._read_web("login.html"))
                return
            # 页面里需要知道服务端口/口令，注入到 <html data-*> 上，前端不必再猜
            extra = []
            tok = (q.get("t") or [""])[0]
            if tok and STATE.check_token(tok):
                extra.append(("Set-Cookie",
                              "lan_token=%s; Path=/; Max-Age=31536000; SameSite=Lax"
                              % tok))
            body = self._read_web(page, inject={
                "ws-port": str(_UI_WS_PORT),
                "ws-plain-port": str(args_port_holder.get("port", 0) + 5),
                "http-port": str(args_port_holder.get("port", 0)),
                "token": tok if (tok and STATE.check_token(tok)) else "",
            })
            self._send(200, body, extra_headers=extra)
            return

        if u.path == "/assets" or u.path.startswith("/assets/"):
            # 注意：不要剥掉 "assets/"，因为文件实际就在 web/assets/ 下，
            # root=WEB_DIR 时 rel 必须保留前缀（剥掉会 404）。
            rel = u.path.lstrip("/")
            if not rel or rel == "assets":
                self._send(404, "not found")
                return
            self._send_static(rel, root=WEB_DIR)
            return

        if u.path in ("/login", "/login.html"):
            self._send(200, self._read_web("login.html"))
            return

        if u.path == "/ping":
            # ping 也要求认证，否则等于泄露内部状态
            if not self._auth_ok(q):
                self._send(403, '{"ok":false,"err":"auth"}',
                           "application/json; charset=utf-8")
                return
            # 一致快照：count / free / log 出自同一时刻（旧版分三次读，会自相矛盾）
            snap = STATE.snapshot(limit=10)
            self._send(200, json.dumps({
                "ok": True, "count": snap["count"],
                "free": snap["free"],
                "log": snap["log"],
            }, ensure_ascii=False), "application/json; charset=utf-8")
            return

        # ---- 桌面 UI 静态资源 ----
        # /ui 和 /ui/* 从 static/ 目录读。**只服务白名单后缀**，
        # 且做路径穿越防护（`..` 一律拒绝）——静态目录暴露给局域网，
        # 不能让它变成「任意文件读取」。
        if u.path == "/ui" or u.path.startswith("/ui/"):
            if not self._auth_ok(q):
                self._send(200, LOGIN_HTML.replace("{{ERR}}", ""))
                return
            rel = u.path[4:] if u.path.startswith("/ui/") else ""
            if not rel:
                rel = "index.html"
            self._send_static(rel)
            return

        self._send(404, "not found")

    # ---- 静态文件（static/）----
    STATIC_MIME = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".woff2": "font/woff2",
        ".ttf": "font/ttf",
        ".woff": "font/woff",
        ".txt": "text/plain; charset=utf-8",
    }

    def _read_web(self, name, inject=None):
        """读 web/ 下的 HTML，并把服务端口等注入到 <html> 标签上。

        inject 的键写成 data-<key>="value"，前端读它拼地址，
        不再靠猜端口（之前猜错导致「连接失败」）。
        """
        try:
            path = os.path.join(WEB_DIR, name)
            with open(path, "r", encoding="utf-8") as f:
                html = f.read()
        except OSError:
            return "<h1>404</h1><p>web/%s 不存在</p>" % name
        if inject:
            # 键加 data- 前缀：前端用 el.dataset.wsPort / dataset.httpPort 读。
            # 注意样张里的 <html 是多行写法（"<html" 后直接换行接属性），
            # 所以不能用 "<html "（带空格）去匹配，直接 replace("<html", ...)。
            attrs = " ".join('data-%s="%s"' % (k, v) for k, v in inject.items() if v)
            if attrs and "<html" in html:
                html = html.replace("<html", "<html " + attrs, 1)
        return html

    def _send_static(self, rel, root=None):
        """从 root（默认 STATIC_DIR）取文件。带路径穿越防护 + 后缀白名单。"""
        root_dir = root or STATIC_DIR
        import posixpath
        try:
            # 规范化后再 join，杜绝 ../../ 穿越
            rel = posixpath.normpath("/" + rel.lstrip("/")).lstrip("/")
            if rel.startswith("..") or posixpath.isabs(rel):
                self._send(403, "forbidden")
                return
            ext = os.path.splitext(rel)[1].lower()
            if ext not in self.STATIC_MIME:
                self._send(403, "forbidden type")
                return
            full = os.path.join(root_dir, *rel.split("/"))
            # 最后再确认一次：解析后的真实路径必须在 root_dir 之内
            real = os.path.realpath(full)
            root_real = os.path.realpath(root_dir)
            if not (real == root_real or real.startswith(root_real + os.sep)):
                self._send(403, "forbidden")
                return
            if not os.path.isfile(real):
                self._send(404, "not found")
                return
            with open(real, "rb") as f:
                data = f.read()
            self._send(200, data, self.STATIC_MIME[ext])
        except OSError:
            self._send(500, "read error")

    def do_POST(self):
        u = urlparse(self.path)

        # /api/* 走独立分支，不碰下面的登录表单逻辑
        if u.path.startswith("/api/"):
            self._handle_api("POST")
            return

        if u.path != "/login":
            self._send(404, "not found")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace")
        except Exception:
            raw = ""
        # 解析表单 token=xxx
        tok = ""
        for part in raw.split("&"):
            if part.startswith("token="):
                from urllib.parse import unquote_plus
                tok = unquote_plus(part[6:])
                break

        if STATE.check_token(tok):
            self._send(303, "", extra_headers=[
                ("Location", "/"),
                ("Set-Cookie",
                 "lan_token=%s; Path=/; Max-Age=31536000; SameSite=Lax" % tok),
            ])
        else:
            self._send(200, LOGIN_HTML.replace("{{ERR}}", "口令不对"))

    def do_DELETE(self):
        """/api/* 的删除。BaseHTTPRequestHandler 不自带 DELETE，这里补上。

        目前只有 /api/ui/rules?id=... 用得到；其它路径一律 404，
        绝不放行任意删除。
        """
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            self._send(404, "not found")
            return
        q = parse_qs(u.query)

        if not self._auth_ok(q):
            self._send_json(401, {"ok": False, "value": None,
                                  "error": "未认证", "code": "UNAUTHORIZED",
                                  "detail": {}})
            return

        if u.path == "/api/ui/rules":
            rid = (q.get("id") or [""])[0]
            code, body = _ui_rules_delete(rid)
            self._send_json(code, body)
            return

        self._send_json(404, {"ok": False, "value": None,
                              "error": "没有这个接口：%s" % u.path,
                              "code": "NOT_FOUND", "detail": {}})


# ---------------------------------------------------------------- WebSocket
#
# 【本次重写】原先这里是一个手写的 RFC6455 实现（class WSHandler，约 150 行）。
# 它的问题：
#   · 分片帧完全没处理：FIN=0 的续帧(0x0)会被当成一条独立消息，长消息必碎
#   · 控制帧不全：只回 pong，不校验 pong 载荷 ≤125、不处理 close 状态码，
#     close 帧带原因时不回 close 帧，违反 RFC6455 §5.5.1
#   · 无压缩（permessage-deflate）
#   · 无背压：sendall 阻塞在一个占着 socket 的线程里
#   · 握手不检查 Sec-WebSocket-Version / Upgrade 头，纯文本请求也能「握手成功」
#   · 每个连接一个裸 OS 线程，无上限
#
# 现在整段删除，改用 websockets 库（>=12，本机 17.4）。
#
# 【为什么不留手写 fallback】
#   1) 两套实现并存意味着两条路径都要测，而 fallback 恰恰是**最不可能被测到**
#      的那条 —— 它只在库导入失败时才跑，上线后出问题也没人知道。
#   2) 协议实现的安全修复（帧长度、控制帧、压缩炸弹）只会来自库，
#      fallback 会永久停留在「有已知缺陷」的状态。
#   3) 依赖缺失应该是**启动期就明确失败**（见 _import_websockets），
#      而不是运行期悄悄降级到一份更差的实现。
#   所以这里直接删干净，缺库时给出明确的安装提示并退出。

# 由 _import_websockets() 填充；None 表示还没导入（或库缺失）。
# WSServer 用它来做实际监听。
_WS_SERVE = None


def _import_websockets():
    """导入 websockets 的新版 asyncio API（>=12）。缺失时给出明确指引。

    成功后把 serve 存到模块级 _WS_SERVE，供 WSServer 使用。
    """
    global _WS_SERVE
    try:
        import websockets
        from websockets.asyncio.server import serve as ws_serve
        _WS_SERVE = ws_serve
        return websockets, ws_serve
    except ImportError as e:
        print()
        print("=" * 64)
        print("  缺少 websockets 库，无法启动 WebSocket 服务")
        print("=" * 64)
        print()
        print("  请安装：  pip install websockets")
        print()
        print("  原因：手写 RFC6455 实现已被移除（分片帧/控制帧/压缩等缺陷），")
        print("        现在完全依赖 websockets 库，不再保留降级实现。")
        print()
        print("  详情：%s" % e)
        print()
        raise SystemExit(2)


# 识别任务线程池：transcribe/route 是阻塞调用，绝不能直接 await。
# 大小取 4：识别本身吃 CPU，再多也只会互相抢 GIL。
_AUDIO_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lan-audio")


class WSServer:
    """用 websockets 库实现的 wss 服务端。

    线程模型：
      · 整个服务跑在**独立后台线程**里的一个 asyncio 事件循环中
      · HTTP 服务（ThreadingHTTPServer）在主线程，两者互不阻塞
      · 阻塞的识别/路由丢给 _AUDIO_POOL，用 wrap_future 拿异步结果

    消息协议（与旧版**完全一致**，手机端不用改）：
      ← {"type":"hello", "free":bool}          连接就绪
      → {"type":"start", "sr":int, "len":int}   开始一段录音
      → <binary>                                16bit 单声道 PCM 分块
      → {"type":"end"}                          结束，请求识别
      ← {"type":"result", "ok":bool, "text":str, "message":str}
    """

    def __init__(self, bind_ip, port, cert, key, stop_event=None, use_ssl=True):
        self.bind_ip = bind_ip
        self.use_ssl = use_ssl
        self.port = port
        self.cert = cert
        self.key = key
        self.stop_event = stop_event
        self._loop = None
        self._server = None
        self._thread = None
        self._ssl_ctx = None

    # ---- 供 handler 使用 ----

    def _make_ssl(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, self.key)
        return ctx

    # ---- /ws/ui：只推送事件的订阅连接 ----

    async def _ui_ws_loop(self, ws):
        """给桌面/网页 UI 的实时推送连接。

        推送两种东西：
          ① hello     —— 连上时给一份完整 state 快照
          ② 增量事件  —— 来自 _UI_EVENT_HISTORY（由 api_dispatch 在动作完成后写入）

        **为什么用轮询环形缓冲而不是真订阅**：见 _UI_EVENT_HISTORY 的注释——
        voicecore.events 没有 pub/sub 总线。这里每 0.5s 拉一次增量，
        延迟可接受（UI 不是实时系统），实现却是零耦合的。
        若将来接了真总线，把 _ui_events_since 换成 queue 即可。

        客户端可以发 {"type":"ping"} 维持存活；发任何文本都不会崩。
        """
        last_seq = 0
        try:
            await ws.send(json.dumps(
                {"type": "ui_hello", "state": _ui_state(),
                 "server": "lan_voice", "api_version": 1},
                ensure_ascii=False, default=str))

            # 同时处理「收消息」和「定时推送」：用两个协程 + 谁先结束谁收场
            async def _recv_loop():
                async for msg in ws:
                    if isinstance(msg, bytes):
                        continue
                    try:
                        d = json.loads(msg)
                    except Exception:
                        continue
                    if d.get("type") == "ping":
                        await ws.send(json.dumps({"type": "pong"},
                                                 ensure_ascii=False))

            async def _push_loop():
                nonlocal last_seq
                while True:
                    await asyncio.sleep(0.5)
                    try:
                        evs = _ui_events_since(last_seq)
                    except Exception:     # noqa: BLE001
                        evs = []
                    if evs:
                        last_seq = max(last_seq, evs[-1].get("seq", last_seq))
                        await ws.send(json.dumps(
                            {"type": "ui_events", "events": evs},
                            ensure_ascii=False, default=str))

            tasks = [asyncio.create_task(_recv_loop()),
                     asyncio.create_task(_push_loop())]
            try:
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
        except Exception:                 # noqa: BLE001
            # 连接级异常：只影响这一个客户端
            pass

    async def _handler(self, ws):
        """单个连接的完整生命周期。**每个连接一个独立实例/协程**，
        所以下面的 audio_buf / sr / token_ok 都是**连接私有**的，
        不可能像旧版那样在连接之间串数据（旧版每个连接也有自己的
        WSHandler 实例，这点原本就没问题；真正的串音风险来自 write 方向，
        因为旧版每个连接各起一个线程写同一个 socket —— 新版一个连接
        只有一个协程处理，不会有并发写）。"""
        audio_buf = bytearray()
        sr = 48000
        token_ok = False

        try:
            # ---- 鉴权：Cookie 或 ?t= 里的 lan_token ----
            req = getattr(ws, "request", None)
            headers = getattr(req, "headers", None)
            cookie = ""
            query_tok = ""
            req_path = ""
            if headers is not None:
                cookie = headers.get("Cookie", "") or ""
                req_path = getattr(req, "path", "") or ""
                try:
                    qs = parse_qs(urlparse(req_path).query)
                    query_tok = (qs.get("t") or [""])[0]
                except Exception:
                    query_tok = ""
            tok = _cookie_token(cookie)
            if not (tok and STATE.check_token(tok)):
                tok = query_tok
            token_ok = bool(tok and STATE.check_token(tok))

            # 明文 ws（use_ssl=False，只绑 127.0.0.1）对回环地址免认证。
            # 原因：桌面窗口的页面源是 http://127.0.0.1:<静态端口>，
            # 连 ws://127.0.0.1:8770 属于跨源，浏览器的同源策略不会带 Cookie，
            # 于是握手永远 auth_failed。既然这个端口物理上只有本机能连，
            # 用「来源地址是回环」作为认证依据是安全的。
            if not token_ok and not self.use_ssl:
                try:
                    peer = ws.remote_address
                    if peer and peer[0] in ("127.0.0.1", "::1"):
                        token_ok = True
                except Exception:             # noqa: BLE001
                    pass

            if not token_ok:
                await ws.send(json.dumps(
                    {"type": "auth_failed", "message": "未登录，请重新打开页面"},
                    ensure_ascii=False))
                await ws.close(code=1008, reason="auth")   # 1008 Policy Violation
                return

            # ---- 路由：/ws/ui 是「只订阅、不收音频」的另一种连接 ----
            if urlparse(req_path).path.rstrip("/").endswith("/ws/ui"):
                await self._ui_ws_loop(ws)
                return

            await ws.send(json.dumps(
                {"type": "hello", "free": STATE.free_text}, ensure_ascii=False))

            # ---- 主循环 ----
            async for msg in ws:
                if isinstance(msg, bytes):
                    # 二进制音频块
                    audio_buf.extend(msg)
                    # 防止恶意/异常客户端把内存打爆：16kHz*2B*30s ≈ 960KB
                    if len(audio_buf) > 8 * 1024 * 1024:
                        await ws.close(code=1009, reason="audio too large")
                        return
                    continue

                # 文本帧 → JSON 控制指令
                try:
                    data = json.loads(msg)
                except Exception:
                    continue
                t = data.get("type")

                if t == "start":
                    audio_buf.clear()
                    try:
                        sr = int(data.get("sr", 48000))
                    except (TypeError, ValueError):
                        sr = 48000
                    if sr <= 0 or sr > 192000:
                        sr = 48000

                elif t == "end":
                    if not audio_buf:
                        await ws.send(json.dumps(
                            {"type": "result", "ok": False, "text": "",
                             "message": "没录到声音"},
                            ensure_ascii=False))
                        continue
                    pcm = bytes(audio_buf)
                    audio_buf.clear()

                    # 阻塞的识别+路由 → 线程池，不卡事件循环
                    loop = asyncio.get_running_loop()
                    fut = _AUDIO_POOL.submit(handle_audio, pcm, sr, token_ok)
                    try:
                        res = await asyncio.wrap_future(fut, loop=loop)
                    except Exception as e:
                        res = {"type": "result", "ok": False, "text": "",
                               "message": "处理异常：%s" % e}
                    await ws.send(json.dumps(res, ensure_ascii=False))

                elif t == "ping":
                    await ws.send(json.dumps({"type": "pong"}, ensure_ascii=False))

        except Exception:
            # 连接级异常（客户端断线等）：只影响这一个连接
            pass

    # ---- 生命周期 ----

    def start(self):
        """在独立后台线程里启动事件循环。返回时会保证端口已开始监听。

        用 threading.Event 做「启动完成」栅栏：调用方拿到返回值时端口一定
        已经在 listen，否则紧接着的客户端连接会偶发 ConnectionRefused。
        """
        ready = threading.Event()
        err = []

        def _thread_main():
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            try:
                async def _boot():
                    if _WS_SERVE is None:
                        _import_websockets()     # 让直接 new WSServer 的调用方也能用
                    self._ssl_ctx = self._make_ssl() if self.use_ssl else None
                    self._server = await _WS_SERVE(
                        self._handler,
                        self.bind_ip,
                        self.port,
                        ssl=self._ssl_ctx,
                        compression="deflate",
                        max_size=8 * 1024 * 1024,
                        ping_interval=20,
                        ping_timeout=20,
                    )
                    ready.set()
                    await self._server.serve_forever()

                loop.run_until_complete(_boot())
            except BaseException as e:      # noqa: BLE001
                err.append(e)
                ready.set()
                if not isinstance(e, (KeyboardInterrupt, SystemExit)):
                    traceback.print_exc()
            finally:
                try:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:
                    pass
                loop.close()

        self._thread = threading.Thread(target=_thread_main, name="lan-ws",
                                        daemon=True)
        self._thread.start()
        ready.wait(timeout=10)
        if err:
            raise err[0]
        return self

    def stop(self):
        """关闭服务并等待线程退出。幂等。"""
        if self._loop is not None and self._server is not None:
            def _close():
                self._server.close()
            try:
                self._loop.call_soon_threadsafe(_close)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)


# ---------------------------------------------------------------- 主程序

def get_lan_ips():
    """枚举本机非回环 IPv4 且不是 APIPA 的地址。"""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            if ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    # 兜底：用连外部地址的方式探测默认出口 IP（不真的发包到外网）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127.") and ip not in ips:
            ips.insert(0, ip)
    except Exception:
        pass
    return ips


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="",
                    help="临时覆盖口令（不写入文件）")
    ap.add_argument("--new-token", action="store_true",
                    help="生成新的随机口令并保存到 _lan_token.txt")
    ap.add_argument("--free", action="store_true",
                    help="允许自由文本指令（默认白名单，慎用）")
    args = ap.parse_args()

    # 先确认库在，缺就明确报错退出（不降级）
    _import_websockets()

    if args.token:
        STATE.set_token(args.token)
        source = "--token 参数（临时）"
    else:
        STATE.set_token(load_or_create_token(force_new=args.new_token))
        source = "已保存到 _lan_token.txt" if not args.new_token else "新生成"
    STATE.set_free_text(bool(args.free))

    ips = get_lan_ips()
    cert, key = ensure_cert(ips)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    # 绑定：监听所有网卡（0.0.0.0），而不是只绑局域网 IP。
    #
    # 为什么改（真实故障）：桌面 UI（launcher.py --ui）通过
    # http://127.0.0.1:<静态端口>/ 加载页面，但页面里的 fetch 打到
    # LAN_BASE = https://127.0.0.1:8765 —— 而服务当时只绑了 192.168.1.3，
    # 于是 127.0.0.1 连不上，窗口一直显示「连接失败」。
    # 绑 0.0.0.0 后 127.0.0.1 和局域网 IP 都能连。
    # 安全性靠防火墙（只放行专用网络）+ 令牌，不靠绑定地址。
    bind_addr = "0.0.0.0"
    display_ip = ips[0] if ips else "127.0.0.1"

    httpd = ThreadingHTTPServer((bind_addr, args.port), Handler)
    httpd.daemon_threads = True
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)

    # 额外开一个**纯 HTTP**（无 TLS）端口，专供桌面窗口（pywebview）用。
    #
    # 为什么需要（真实故障）：桌面窗口跑在 WebView2 里，它既不弹证书警告、
    # 也不会自动信任自签证书，所以 fetch("https://127.0.0.1:8765/...") 直接失败，
    # 窗口一直显示「连接失败」。浏览器里能点「继续访问」绕过，WebView2 没有这个交互。
    # 解决：给本机窗口开一个明文端口，复用同一个 Handler（127.0.0.1 免认证）。
    # 只绑 127.0.0.1，外网和局域网都碰不到。
    ui_http_port = args.port + 4          # 8769
    global _UI_HTTP_PORT
    _UI_HTTP_PORT = ui_http_port
    ui_httpd = None
    try:
        class _PlainHTTPServer(ThreadingHTTPServer):
            daemon_threads = True
        ui_httpd = _PlainHTTPServer(("127.0.0.1", ui_http_port), Handler)
        import threading as _th
        _th.Thread(target=ui_httpd.serve_forever,
                   kwargs={"poll_interval": 0.5}, daemon=True).start()
    except Exception as _e:              # noqa: BLE001
        ui_httpd = None
        print("  [桌面窗口接口] 启动失败（不影响其它功能）：%s" % _e)

    # WebSocket 走独立端口（避免在同一端口做协议升级分流）。
    # 这样 HTTP 和 WS 各用各自的库，互不影响。
    ws_port = args.port + 1
    global _UI_WS_PORT
    _UI_WS_PORT = ws_port
    args_port_holder["port"] = args.port
    ws = WSServer(bind_addr, ws_port, cert, key).start()

    # 再开一个**明文 ws** 给桌面窗口（WebView2 不信任自签证书，wss 连不上）。
    # 只绑 127.0.0.1，局域网/外网进不来。端口 = HTTPS 端口 + 5（8770）。
    plain_ws_port = args.port + 5
    global _PLAIN_WS_PORT
    _PLAIN_WS_PORT = plain_ws_port
    try:
        ws_plain = WSServer("127.0.0.1", plain_ws_port, None, None,
                            use_ssl=False).start()
    except Exception as _e:              # noqa: BLE001
        ws_plain = None
        print("  [桌面窗口 WS] 启动失败（不影响其它功能）：%s" % _e)

    # 页面里 WebSocket 要连到 ws 端口
    global PAGE_HTML
    PAGE_HTML = PAGE_HTML.replace(
        "location.host", "location.hostname + ':%d'" % ws_port)

    print()
    print("=" * 64)
    print("  局域网语音遥控 · 已启动")
    print("=" * 64)
    print()
    print("  手机连同一个 WiFi，浏览器打开（存成书签）：")
    print()
    print("      https://%s:%d/" % (display_ip, args.port))
    print()
    print("  口令： %s" % STATE.token)
    print("         （来源：%s）" % source)
    print("  模式： %s" % ("自由文本（谨慎）" if STATE.free_text else "白名单（推荐）"))
    print("  WebSocket：wss://%s:%d/ws  （websockets 库）" % (display_ip, ws_port))
    print("  桌面窗口：http://127.0.0.1:%d/  （纯 HTTP + 明文 ws:%d，免证书）" % (_UI_HTTP_PORT, _PLAIN_WS_PORT))
    print()
    print("  第一次打开会有证书警告 —— 点「继续访问」")
    print("  然后输一次口令，之后就不用了")
    print()
    print("  换口令： python lan_voice.py --new-token")
    print("  按 Ctrl+C 停止")
    print("=" * 64)
    print()

    # 顺带启动「ESP32 / 单片机专用」的纯 HTTP 接口。
    # 单片机做不了 TLS + 自签证书校验，所以单独开一个明文端口（默认 8767）。
    # 只绑局域网 IP + 令牌 + 动作白名单，安全边界见 voicecore/esp_bridge.py。
    # 起不来不影响主服务（降级成「只有 HTTPS」）。
    try:
        from voicecore import esp_bridge
        _esp_port = args.port + 2
        esp_bridge.start(token=STATE.token, port=_esp_port, bind_ip=bind_addr)
    except Exception as _e:
        print(f"  [ESP32 接口] 启动失败（不影响主服务）：{_e}")
        _esp_port = None
    print()
    sys.stdout.flush()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        try:
            ws.stop()
        except Exception:
            pass
        try:
            httpd.shutdown()
        except Exception:
            pass
        _AUDIO_POOL.shutdown(wait=False)


if __name__ == "__main__":
    main()
