# -*- coding: utf-8 -*-
"""voicecore.audio —— 麦克风 / 录音 / 识别 / 提示音
  _pick_mic / _probe_device / _resolve_mic   选设备
  record_audio                              按住说话录音
  record_audio_quiet                        静默录音（常驻模式）
  _highpass                                 高通滤波
  build_prompt / fix_homophones / transcribe 本地 Whisper 识别 + 纠错
  beep                                      Windows 提示音
_WHISPER 是本模块的模块级模型缓存；launcher 的守护循环直接读写
`audio._WHISPER`（预热模型）。"""

import os
import re
import time
from voicecore import audio, config
from voicecore.config import engine  # noqa: F401
from voicecore.log import get_logger
from voicecore.event_bus import emit

log = get_logger("audio")


def _env():
    """读环境配置。走 launcher.get_env，这样外部（测试）打的补丁能生效。"""
    import launcher
    return launcher.get_env()

# ---- 以下 import 由搬迁脚本按实际引用自动补齐 ----
from voicecore.config import load_json
from voicecore.text import _is_hallucination, fix_homophones, t2s
# ================================================================ 语音

# ================================================================ 语音

def _pick_mic():
    """挑选录音设备：跳过立体声混音和 Sound Mapper，优先真麦克风。

    设备名在中文/英文系统里写法不同，这里用宽松匹配并返回索引。
    """
    try:
        import sounddevice as sd
        cands = []
        for i, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) <= 0:
                continue
            nm = d.get("name", "") or ""
            low = nm.lower()
            if "立体声混音" in nm or "stereo mix" in low or "sound mapper" in low:
                continue
            if ("麦克风" in nm or "microphone" in low or "mic" in low
                    or "麦克风阵列" in nm):
                # 优先直接名为「麦克风」的（不是阵列、不是 line input）
                score = 0
                if nm.strip() == "麦克风" or low.startswith("microphone"):
                    score = 10
                elif "麦克风阵列" in nm or "array" in low:
                    score = 5
                try:
                    api = sd.query_hostapis(d["hostapi"])["name"]
                    if "WASAPI" in api:
                        score += 20
                    elif "MME" in api:
                        score += 10
                except Exception:
                    pass
                cands.append((score, i, nm))
        if not cands:
            return None
        cands.sort(reverse=True)
        return cands[0][1]
    except Exception:
        return None


def _probe_device(idx, seconds=0.6):
    """试录一小段，返回峰值。打不开返回 -1。

    用来在多个候选设备里挑真正能收到声音的那个。
    设备索引会随插拔/换麦克风变化，光看编号或名字都可能选错。
    """
    try:
        import sounddevice as sd
        import numpy as np
        with sd.InputStream(samplerate=16000, channels=1,
                            dtype='int16', device=idx) as stream:
            peak = 0.0
            n = max(1, int(seconds / 0.1))
            for _ in range(n):
                buf, _ = stream.read(1600)
                peak = max(peak, float(np.abs(buf).mean()))
            return peak
    except Exception:
        return -1


def _resolve_mic(env):
    """决定用哪个录音设备。

    mic_mode（_环境 里配置）：
      system  —— 跟随系统默认录音设备（默认，和微信一致）
                 插拔耳机、换麦克风、改系统设置都会自动生效
      name    —— 按 mic_name 关键词匹配设备名
      index   —— 按 mic_device 数字（不推荐，索引会重排）

    无论哪种模式，最终都会短暂试录一次确认能出声音；
    打不开或完全静音时才继续找下一个候选。
    """
    try:
        import sounddevice as sd
    except Exception:
        return None

    mode = (env.get("mic_mode") or "system").strip().lower()

    # ---- system：直接用系统默认输入设备 ----
    if mode == "system":
        try:
            default_in = sd.default.device[0]
        except Exception:
            default_in = None
        try:
            if default_in is None or default_in < 0:
                default_in = sd.query_devices(kind="input")["index"]
        except Exception:
            default_in = None

        if default_in is not None and default_in >= 0:
            nm = sd.query_devices(default_in)["name"]
            peak = _probe_device(default_in)
            if peak == -1:
                emit.log("info", f"  系统默认设备 [{default_in}] {nm} 打不开，改为自动查找")
            else:
                emit.log("info", f"  系统默认设备 [{default_in}] {nm}（峰值 {peak:.0f}）")
                return default_in
        else:
            log.info("  拿不到系统默认录音设备，改为自动查找")

    # ---- 以下是 name / index / system 兜底：按候选顺序找 ----
    devs = list(enumerate(sd.query_devices()))
    inputs = [(i, d) for i, d in devs if d.get("max_input_channels", 0) > 0]

    def is_mix(nm):
        low = (nm or "").lower()
        return ("立体声混音" in (nm or "") or "stereo mix" in low
                or "sound mapper" in low or "主声音捕获" in (nm or ""))

    cands = []          # [(优先级, 索引, 名字)]
    name_pat = (env.get("mic_name") or "").strip()
    if mode == "name" and name_pat:
        for i, d in inputs:
            if name_pat.lower() in (d.get("name") or "").lower():
                cands.append((0, i, d.get("name")))

    idx_cfg = env.get("mic_device")
    if mode == "index" and isinstance(idx_cfg, int):
        for i, d in inputs:
            if i == idx_cfg:
                cands.append((0, i, d.get("name")))

    auto = _pick_mic()
    if auto is not None:
        cands.append((1, auto, sd.query_devices(auto)["name"]))

    # 所有非混音的麦克风类设备作为兜底
    for i, d in inputs:
        nm = d.get("name") or ""
        if not is_mix(nm) and (("麦克风" in nm) or ("microphone" in nm.lower())):
            cands.append((2, i, nm))

    seen = set()
    ordered = []
    for pri, i, nm in sorted(cands):
        if i in seen:
            continue
        seen.add(i)
        ordered.append((pri, i, nm))

    if not ordered:
        return None

    for pri, i, nm in ordered:
        peak = _probe_device(i)
        emit.log("info", f"  试设备 [{i}] {nm} → 峰值 {peak:.0f}")
        if peak > 150:
            emit.log("info", f"  ✅ 选用 [{i}] {nm}")
            return i

    # 都没声音（可能用户没说话），退回优先级最高的那个
    pri, i, nm = ordered[0]
    emit.log("warning", f"  ⚠ 没有设备测到明显声音，先用 [{i}] {nm}")
    return i


def record_audio(seconds_max=10, silence_stop=1.2, silence_threshold=None):
    """录音，返回 wav 路径；失败返回 None

    silence_threshold 默认从 _环境.mic_silence 读，未配置时用 120。
    """
    try:
        import sounddevice as sd
        import soundfile as sf
        import numpy as np
    except ImportError:
        log.info("  缺少录音库：pip install sounddevice soundfile numpy")
        return None

    SR = 16000
    env = _env()
    if silence_threshold is None:
        silence_threshold = float(env.get("mic_silence", 120))

    dev_index = _resolve_mic(env)

    try:
        sd.default.device = (dev_index, None) if dev_index is not None else sd.default.device
    except Exception:
        pass

    hold_key = env.get("hold_key", "f9")
    is_held = None
    if hold_key:
        try:
            import keyboard as _kb
            is_held = lambda: _kb.is_pressed(hold_key)
        except Exception:
            is_held = None

    # F10 少数模式：录音期间每帧采样 F10，松开 F9 那一刻再采一次判定。
    # 判定规则见 voicecore.minor_mode（松开时还按着 / 期间持续 ≥0.3s）。
    # 这里只负责采样与写入状态，不阻塞录音，也不改变音频处理。
    tracker = None
    try:
        from voicecore.minor_mode import F10Tracker, clear_minor
        tracker = F10Tracker(key=env.get("minor_key", "f10"))
        clear_minor()
    except Exception:
        tracker = None

    if is_held is not None:
        emit.log("info", f"  >>> 按住 [{hold_key.upper()}] 说话，松开结束")
    else:
        emit.log("info", f"  >>> 开始说话（静音 {silence_stop}s 自动停止）")
    if dev_index is not None:
        try:
            emit.log("info", f"  麦克风：{sd.query_devices(dev_index)['name']}")
        except Exception:
            pass
    emit.log("info", f"  静音阈值：{silence_threshold:.0f}")

    frames = []
    silent_start = None
    start = time.time()
    peak = 0.0
    min_len = 0.3          # 至少录这么久，避免一上来就被判定「松手」
    saw_press = False      # 是否观察到按下过

    try:
        with sd.InputStream(samplerate=SR, channels=1, dtype='int16',
                            device=dev_index) as stream:
            while True:
                buf, _ = stream.read(int(SR * 0.1))
                frames.append(buf.copy())
                if tracker is not None:
                    tracker.sample()

                amp = float(np.abs(buf).mean())
                peak = max(peak, amp)
                elapsed = time.time() - start

                if is_held is not None:
                    pressed = is_held()
                    if pressed:
                        saw_press = True
                    # 两种收尾：
                    #   1) 按下过之后松开 → 正常结束
                    #   2) 录够了 min_len 却始终没检测到按下 → 键盘事件没拿到，
                    #      退回静音模式，不能一帧就停
                    if saw_press:
                        if not pressed:
                            # 松开 F9 的这一刻立刻判定 F10 是否还按着
                            if tracker is not None:
                                tracker.finish()
                            for _ in range(2):
                                b2, _ = stream.read(int(SR * 0.05))
                                frames.append(b2.copy())
                            break
                    elif elapsed > min_len:
                        if amp < silence_threshold:
                            silent_start = silent_start or time.time()
                            if time.time() - silent_start > silence_stop:
                                break
                        else:
                            silent_start = None
                else:
                    # 静音模式：连续低于阈值才停
                    if amp < silence_threshold:
                        silent_start = silent_start or time.time()
                        if time.time() - silent_start > silence_stop:
                            break
                    else:
                        silent_start = None

                if elapsed > seconds_max:
                    break
    except Exception as e:
        emit.log("error", f"  录音失败：{e}")
        if tracker is not None:
            try:
                from voicecore.minor_mode import clear_minor
                clear_minor()
            except Exception:
                pass
        return None

    if not frames:
        if tracker is not None:
            try:
                from voicecore.minor_mode import clear_minor
                clear_minor()
            except Exception:
                pass
        return None

    # 正常录完：写入本次是否少数模式（静音模式/超时路径在这里补 finish）
    if tracker is not None:
        try:
            from voicecore.minor_mode import mark_minor
            if not tracker.finished:
                tracker.finish()
            mark_minor(tracker.is_minor)
            if tracker.is_minor:
                emit.log("info", "  [少数模式] 本次按住 F10：匹配包含 code/installer/archive")
        except Exception:
            pass

    import numpy as np
    audio = np.concatenate(frames, axis=0)
    dur = len(audio) / SR

    # 音量诊断：让用户知道自己录进去的有多响
    if peak < silence_threshold:
        emit.log("warning", f"  !! 录到的峰值 {peak:.0f} 低于静音阈值 {silence_threshold:.0f}")
        log.info("     可能原因：麦克风音量太小 / 说话太轻 / 设备选错")
        log.info("     解决：控制面板 → 声音 → 录制 → 麦克风 → 属性 → 级别 → 拉高")
    elif peak < silence_threshold * 3:
        emit.log("warning", f"  音量偏低（峰值 {peak:.0f}），识别可能不准")

    # 高通滤波：去掉 50/100Hz 工频嗡嗡声和低频环境噪声。
    # 实测现场录到的主频是 50Hz（市电干扰），强度是其它频率的 5 倍，
    # 不切掉的话 Whisper 会把它当成人声去硬猜，输出循环的胡话。
    hp = float(env.get("mic_highpass", 120))
    if hp > 0:
        try:
            audio = _highpass(audio, SR, hp)
        except Exception:
            pass

    path = os.path.join(config.BASE_DIR, "_tmp_voice.wav")
    import soundfile as sf
    sf.write(path, audio, SR)
    # 录音事件：log.audio 渲染出来与原来的 print 逐字一致
    log.audio("录音", dur=dur, peak=peak)
    return path if dur >= 0.3 else None


def _highpass(x, sr, fc=120):
    """一阶 IIR 高通滤波，返回 float32 并做峰值归一化。

    一阶够用：主要目的是压掉 50Hz 工频及其谐波，人声基频 85Hz 以上基本不受影响。
    """
    import numpy as np
    x = np.asarray(x, dtype=np.float32)
    if x.size == 0:
        return x
    # 转成 -1..1 再处理（原数据是 int16 量级）
    m = float(np.abs(x).max())
    if m > 1.5:
        x = x / 32768.0
    rc = 1.0 / (2.0 * np.pi * fc)
    dt = 1.0 / sr
    alpha = rc / (rc + dt)
    y = np.empty_like(x)
    prev_x = 0.0
    prev_y = 0.0
    for i in range(x.size):
        cur = alpha * (prev_y + x[i] - prev_x)
        y[i] = cur
        prev_x = x[i]
        prev_y = cur
    # 归一化到 0.9 峰值，让 Whisper 拿到合适幅度
    mm = float(np.abs(y).max())
    if mm > 0:
        y = y / mm * 0.9
    return y.astype(np.float32)


_WHISPER = {"model": None}


def build_prompt(apps=None, books=None):
    """从 apps.json / playbooks.json 自动生成本地识别用的词表提示。

    Whisper 的 initial_prompt 本质是「给它一段像输出内容的文本」，
    把应用名、别名、剧本触发词全塞进去，专有名词才不会按音近字猜。
    """
    words = []
    seen = set()

    def add(w):
        w = (w or "").strip()
        if not w or w.startswith("_") or w in seen:
            return
        # 「看B站」这种前缀词，连同去掉前缀的短形式一起给
        seen.add(w)
        words.append(w)

    try:
        if apps is None:
            apps = load_json(os.path.join(config.BASE_DIR, "apps.json"))
        if books is None:
            books = load_json(os.path.join(config.BASE_DIR, "playbooks.json"))
    except Exception:
        apps, books = {}, {}

    for name, cfg in (apps or {}).items():
        # 已废弃的不进词表，否则反而干扰识别
        if name.startswith("_") or not isinstance(cfg, dict):
            continue
        if "launch" not in cfg:
            continue
        add(name)
        for a in cfg.get("aliases", []):
            add(a)

    if books:
        for name, book in books.items():
            if name.startswith("_") or not isinstance(book, dict):
                continue
            if "steps" not in book:
                continue
            for t in book.get("triggers", []):
                add(re.sub(r"\{\w+\}", "", t))

    # 单字符词对识别没帮助，还会干扰语言模型
    words = [w for w in words if len(w) >= 2]

    # 只保留中文词。英文别名（iqiyi/tiktok/bilibili/notepad…）对中文识别没有帮助，
    # 反而会让模型分心去吐英文。
    cn = []
    for w in words:
        if re.search(r"[\u4e00-\u9fff]", w):
            cn.append(w)
    words = cn

    # 词表长度是有代价的：太短没效果，太长会让 Whisper 在听不清时
    # 直接照抄 prompt 内容（实测出现过「课助手、课助手…」循环）。
    # 限制在 40 个词以内。
    head = "以下是普通话语音指令，简体中文。"
    body = "、".join(words[:40])
    return f"{head}{body}。"


# ================================================================ 识别

def transcribe(wav_path):
    """本地 Whisper 识别"""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        log.info("  缺少识别库：pip install faster-whisper")
        return None

    if _WHISPER["model"] is None:
        size = _env().get("whisper_size", "base")
        root = _env().get("whisper_model_path") or os.path.join(config.BASE_DIR, "models")
        emit.log("info", f"  加载 Whisper {size}（{root}）...")
        _WHISPER["model"] = WhisperModel(
            size, device="cpu", compute_type="int8", download_root=root)

    # 用 soundfile 自己读 wav 成 float32，绕开 av 的解码（av 新版删了 metadata_errors）
    audio = None
    try:
        import soundfile as sf
        import numpy as np
        data, sr = sf.read(wav_path, dtype="float32", always_2d=True)
        audio = np.mean(data, axis=1)  # 多声道转单声道
        if sr != 16000:
            # 简单重采样
            n = int(len(audio) * 16000 / sr)
            idx = np.linspace(0, len(audio) - 1, n)
            audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
        audio = audio.astype(np.float32)
    except Exception as e:
        emit.log("error", f"  读音频失败：{e}")
        return None

    env = _env()
    # 这些参数在真机踩过坑：
    #   vad_filter 对「按住说一句」的短音频会误判成静音（duration_after_vad=0），
    #   所以默认关掉；长音频场景才需要它。
    use_vad = bool(env.get("whisper_vad", False))
    kwargs = dict(
        language="zh",
        beam_size=5,
        initial_prompt=build_prompt(),
        condition_on_previous_text=False,
        temperature=0,
        compression_ratio_threshold=2.4,
        no_speech_threshold=0.6,
    )
    if use_vad:
        kwargs["vad_filter"] = True
        kwargs["vad_parameters"] = {"min_silence_duration_ms": 300}
    else:
        kwargs["vad_filter"] = False

    # 大模型（small 及以上）在纯静音上硬编得更凶，文本层面根本抓不出来：
    # 实测 3 秒静音 → 「听网易云、网易云、网易云。」，环境噪声 → 「网易云」。
    # 但这时 faster-whisper 的 no_speech_prob 高达 0.93~0.97，而有语音时是 0.00，
    # 分得很开。所以只对 small 及以上拿它做一道保险，base 不动（base 静音时
    # 这个值只有 0.53，用同样的阈值会误杀真实语音）。
    size_now = _env().get("whisper_size", "base")
    gate = size_now in ("small", "medium", "large", "large-v2", "large-v3")

    try:
        segs, info = _WHISPER["model"].transcribe(audio, **kwargs)
        segs = list(segs)
        texts = [s.text for s in segs]
    except Exception as e:
        emit.log("error", f"  识别失败：{e}")
        return None

    raw = "".join(texts).strip()

    # 语音/非语音判定（只对 small+ 生效）
    if gate and segs:
        nv = max(s.no_speech_prob for s in segs)
        if nv >= 0.8:
            emit.log("warning", f"  ⚠ 判定为无有效语音（no_speech_prob={nv:.2f}），已丢弃：{raw[:40]!r}")
            return None

    # 幻觉检测：Whisper 听不清时会硬编 —— 照抄 initial_prompt、字符级循环、
    # 整句同一个字。实测「请请请请请请语」「看B站、看B站…×40」都是这么来的。
    # 判定规则见 _is_hallucination()，丢弃时 raw 清空 → 返回 None → 上层提示「再说一次」。
    why = _is_hallucination(raw)
    if why:
        emit.log("warning", f"  ⚠ 识别结果疑似幻觉（{why}），已丢弃：{raw[:40]!r}")
        raw = ""

    # 同音字纠错：必须在 t2s 之后、返回之前。
    # t2s 处理繁体，纠错表用的是简体字形，顺序反过来会漏修。
    simp = t2s(raw)
    text = fix_homophones(simp).strip()
    if simp and text != simp.strip():
        emit.log("info", f"  同音字纠错：{simp!r} → {text!r}")
    return text or None


def record_audio_quiet(seconds_max=15):
    """静默版录音（常驻模式用，不打印设备信息）"""
    try:
        import sounddevice as sd
        import numpy as np
        import soundfile as sf
    except ImportError:
        return None

    SR = 16000
    dev = _env().get("mic_device")
    hold_key = _env().get("hold_key", "f9")

    try:
        import keyboard as _kb
        is_held = lambda: _kb.is_pressed(hold_key)
    except Exception:
        is_held = None

    # F10 少数模式采样（常驻模式走这条录音路径）
    tracker = None
    try:
        from voicecore.minor_mode import F10Tracker, clear_minor
        tracker = F10Tracker(key=_env().get("minor_key", "f10"))
        clear_minor()
    except Exception:
        tracker = None

    frames = []
    start = time.time()

    try:
        with sd.InputStream(samplerate=SR, channels=1, dtype='int16', device=dev) as stream:
            while True:
                buf, _ = stream.read(int(SR * 0.05))
                frames.append(buf.copy())
                if tracker is not None:
                    tracker.sample()

                if is_held is not None and not is_held():
                    # 松开 F9 的那一刻立刻判定 F10 是否还按着
                    if tracker is not None:
                        tracker.finish()
                    for _ in range(3):   # 补 0.15s 尾音
                        b2, _ = stream.read(int(SR * 0.05))
                        frames.append(b2.copy())
                    break

                if time.time() - start > seconds_max:
                    break
    except Exception:
        if tracker is not None:
            try:
                from voicecore.minor_mode import clear_minor
                clear_minor()
            except Exception:
                pass
        return None

    if not frames:
        if tracker is not None:
            try:
                from voicecore.minor_mode import clear_minor
                clear_minor()
            except Exception:
                pass
        return None

    audio = np.concatenate(frames, axis=0)
    dur = len(audio) / SR
    if dur < 0.25:
        if tracker is not None:
            try:
                from voicecore.minor_mode import clear_minor
                clear_minor()
            except Exception:
                pass
        return None

    # 音量太小的直接丢
    if float(np.abs(audio).max()) < 300:
        if tracker is not None:
            try:
                from voicecore.minor_mode import clear_minor
                clear_minor()
            except Exception:
                pass
        return None

    if tracker is not None:
        try:
            from voicecore.minor_mode import mark_minor
            if not tracker.finished:
                tracker.finish()
            mark_minor(tracker.is_minor)
        except Exception:
            pass

    path = os.path.join(config.BASE_DIR, "_tmp_voice.wav")
    sf.write(path, audio, SR)
    return path


# ================================================================ 提示音

# ================================================================ 常驻守护

def beep(kind="start"):
    """提示音：让你知道它在工作"""
    try:
        import winsound
        if kind == "start":
            winsound.Beep(880, 60)      # 高音：开始录音
        elif kind == "stop":
            winsound.Beep(520, 60)      # 低音：停止录音
        elif kind == "ok":
            winsound.Beep(1046, 70)     # 更高：成功
            winsound.Beep(1318, 90)
        elif kind == "fail":
            winsound.Beep(330, 200)     # 低沉：失败
    except Exception:
        pass
