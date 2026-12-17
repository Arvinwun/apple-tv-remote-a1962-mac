#!/usr/bin/env python3
"""遥控器麦克风 → 本地转写 → 粘贴（HCI 抓包路线）。

为什么走 HCI：macOS 的 HOGP 驱动把遥控器的 0xFA 报告压缩成 2 字节，语音负载
读不到；CoreBluetooth 又被系统过滤掉 HID 服务。所以这里直接抄蓝牙控制器 →
主机的 HCI 日志，从 ATT Handle 0x0023（遥控器麦克风）的 Notification 里把
Opus 帧捞出来。思路来自 Jack-R1/SiriRemoteVoiceControl (MIT)。

依赖（缺一不可）：
1. Apple 官方描述文件「Bluetooth Logging for macOS」（在系统设置里安装，3 天自动过期）；
2. `packetlogger` CLI（随 Additional Tools for Xcode 的 PacketLogger.app 提供），**需要 root**；
3. libopus（用来解码 Opus 帧，默认在 homebrew / anaconda 的 lib 里找）。

数据格式（实测 macOS 26 + PacketLogger 26.0.0，`-f itpnhdflr`）：
- 每行一条 HCI ACL 分片，raw 列 31 字节：4B ACL 头 + 27B L2CAP 数据；
  PB flag=2 开始、=1 继续，4 片拼成一条 108B 的 L2CAP 消息；
- L2CAP: 长度(2) + CID(2, 0x0004=ATT) + ATT PDU；
- ATT: opcode 0x1B(Handle Value Notification) + handle 0x0023 + value；
- value 三种：
    * 00 10  → 语音开始
    * 10 00  → 语音结束
    * 101B  → 6B 前缀 + [len][0xB8][opus len 字节] + 尾部填充；0xB8 是 Opus TOC
- 一帧约 20ms；libopus 以 16 kHz 单声道解出来的 PCM 正好喂给 whisper。
"""
import ctypes
import os
import stat
import subprocess
import sys
import threading
import time

_STATE_DIR = "/Library/Application Support/SiriRemoteHCI"
_CACHE = os.path.expanduser("~/Library/Caches")
DAEMON_PLIST = "/Library/LaunchDaemons/com.arvin.siriremote.hci.plist"
PACKETLOGGER = "/Applications/PacketLogger.app/Contents/Resources/packetlogger"
REMOTE_ATT_HANDLE = 0x0023
OPUS_RATE = 16000
MIN_SECONDS = 0.35


def daemon_installed():
    """装了 root LaunchDaemon 后就不需要每次弹管理员授权了。"""
    return os.path.exists(DAEMON_PLIST)


def fifo_path():
    env = os.environ.get("SIRI_HCI_FIFO")
    if env:
        return env
    if daemon_installed():
        return os.path.join(_STATE_DIR, "hci.fifo")
    return os.path.join(_CACHE, "siriremote-hci.fifo")


def capture_pid_path():
    env = os.environ.get("SIRI_HCI_PID")
    if env:
        return env
    if daemon_installed():
        return os.path.join(_STATE_DIR, "capture.pid")
    return os.path.join(_CACHE, "siriremote-hci.pid")


FIFO_PATH = fifo_path()
CAPTURE_SH = os.path.join(_CACHE, "siriremote-hci-capture.sh")
CAPTURE_PID = capture_pid_path()


def _info_stderr(msg):
    print("[hci-voice] " + msg, file=sys.stderr, flush=True)


def _load_libopus():
    cands = [
        os.environ.get("LIBOPUS", ""),
        "/opt/homebrew/lib/libopus.0.dylib",
        "/opt/homebrew/lib/libopus.dylib",
        "/opt/anaconda3/lib/libopus.0.dylib",
        "/usr/local/lib/libopus.0.dylib",
    ]
    for p in cands:
        if p and os.path.exists(p):
            try:
                return ctypes.CDLL(p)
            except OSError:
                continue
    raise RuntimeError("找不到 libopus（brew install opus，或设置 LIBOPUS 环境变量）")


class OpusDecoder:
    """薄薄一层 ctypes 包装，把一帧 Opus 解成 s16le PCM。"""

    def __init__(self, rate=OPUS_RATE, channels=1):
        self.lib = _load_libopus()
        self.lib.opus_decoder_create.restype = ctypes.c_void_p
        self.lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int,
                                                 ctypes.POINTER(ctypes.c_int)]
        self.lib.opus_decode.restype = ctypes.c_int
        self.lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                         ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
        self.lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        err = ctypes.c_int(0)
        self._dec = self.lib.opus_decoder_create(rate, channels, ctypes.byref(err))
        if not self._dec or err.value != 0:
            raise RuntimeError("opus_decoder_create 失败: %d" % err.value)
        self._buf = (ctypes.c_int16 * 4800)()   # 16k 最多 120ms=1920 样本，4800 够宽裕

    def decode(self, data):
        n = self.lib.opus_decode(self._dec, data, len(data), self._buf, 4800, 0)
        if n < 0:
            return None
        return ctypes.string_at(self._buf, n * 2)

    def close(self):
        if getattr(self, "_dec", None):
            try:
                self.lib.opus_decoder_destroy(self._dec)
            except Exception:
                pass
            self._dec = None

    def __del__(self):
        self.close()


class BlackHoleSpeaker:
    """把 16k 单声道 PCM 实时写进 BlackHole 2ch → 系统里多出一个麦克风输入源。

    任何 App 选「BlackHole 2ch」当输入，就能用遥控器说话。
    做法：16k→48k（零阶保持），交织成双声道 float32，写进 OutputStream；
    回调里缓冲不够就补零（没说话时就是静音，App 的录音不会断）。
    """

    def __init__(self, device_name="BlackHole 2ch", out_rate=48000, channels=2):
        import sounddevice as sd
        idx = None
        for i, d in enumerate(sd.query_devices()):
            if device_name.lower() in d["name"].lower() and d["max_output_channels"] >= channels:
                idx = i
                break
        if idx is None:
            raise RuntimeError("找不到虚拟声卡 %r（需要先安装 BlackHole 2ch）" % device_name)
        self._sd = sd
        self.device = idx
        self.device_name = sd.query_devices(idx)["name"]
        self.rate = out_rate
        self.channels = channels
        self._buf = bytearray()
        self._lock = threading.Lock()
        # 遥控器收音偏小（实测说话 rms 0.006~0.028，底噪 0.0008），系统 ASR 的 VAD
        # 容易判成「没说话」→ 空结果。加 +12dB 增益（可 SIRI_MIC_GAIN 调）。
        try:
            self.gain = float(os.environ.get("SIRI_MIC_GAIN", "4"))
        except ValueError:
            self.gain = 4.0
        self._stream = sd.OutputStream(device=idx, samplerate=out_rate, channels=channels,
                                       dtype="float32", blocksize=int(out_rate * 0.02),
                                       callback=self._cb)
        self._stream.start()

    def write_pcm16_16k(self, pcm):
        import numpy as np
        a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if a.size == 0:
            return
        if self.gain != 1.0:
            a = np.clip(a * self.gain, -1.0, 1.0)
        a = np.repeat(a, self.rate // OPUS_RATE)          # 16k -> 48k（语音够用）
        st = np.repeat(a, self.channels)
        with self._lock:
            self._buf.extend(st.tobytes())
            cap = self.rate * self.channels * 4           # 最多缓冲 1 秒，防止堆积滞后
            excess = len(self._buf) - cap
            if excess > 0:
                excess -= excess % (4 * self.channels)    # 按帧对齐裁，别切出半个样本
                del self._buf[:excess]

    def _cb(self, outdata, frames, time_info, status):
        need = frames * self.channels
        take = 0
        chunk = b""
        with self._lock:
            have = len(self._buf) // 4
            take = min(need, have)
            take -= take % self.channels
            if take:
                chunk = bytes(self._buf[:take * 4])
                del self._buf[:take * 4]
        outdata.fill(0)
        if take:
            import numpy as np
            outdata[:take // self.channels] = np.frombuffer(chunk, dtype=np.float32).reshape(-1, self.channels)

    def close(self):
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass


class VoiceStreamParser:
    """把 PacketLogger 的逐行文本还原成遥控器语音事件。"""

    def __init__(self, on_start=None, on_opus=None, on_end=None):
        self.on_start, self.on_opus, self.on_end = on_start, on_opus, on_end
        self._cur = {}          # 连接句柄 -> 正在重组的 L2CAP 字节
        self.started = False

    def feed_line(self, line):
        if "\t" not in line:
            return
        cols = line.split("\t")
        if len(cols) < 8 or cols[4] != "RECV":
            return
        raw_s = cols[7]
        if not raw_s.strip():
            return
        try:
            raw = bytes(int(x, 16) for x in raw_s.split())
        except ValueError:
            return
        if len(raw) < 5:
            return
        self.feed_fragment(cols[3], raw)

    def feed_fragment(self, handle, raw):
        flag = (raw[1] >> 4) & 0x3
        plen = raw[2] | (raw[3] << 8)
        payload = raw[4:4 + plen]
        if flag == 1:                       # continuing fragment
            buf = self._cur.get(handle)
            if buf is None:
                return
            buf += payload
        else:                               # 0/2/3 都当新 L2CAP 消息开始
            buf = bytearray(payload)
            self._cur[handle] = buf
        self._drain(handle)

    def _drain(self, handle):
        buf = self._cur.get(handle)
        while buf is not None and len(buf) >= 4:
            need = 4 + (buf[0] | (buf[1] << 8))
            if len(buf) < need:
                return
            msg = bytes(buf[:need])
            del buf[:need]
            self._handle_l2cap(msg)

    def _handle_l2cap(self, msg):
        if len(msg) < 7 or msg[2] != 0x04 or msg[3] != 0x00:      # ATT CID
            return
        pdu = msg[4:]
        if pdu[0] != 0x1B or (pdu[1] | (pdu[2] << 8)) != REMOTE_ATT_HANDLE:
            return
        self._handle_value(pdu[3:])

    def _handle_value(self, v):
        if v == b"\x00\x10":
            self.started = True
            if self.on_start:
                self.on_start()
            return
        if v == b"\x10\x00":
            if self.started and self.on_end:
                self.on_end()
            self.started = False
            return
        if len(v) == 101 and v[7] == 0xB8:
            ln = v[6]
            if ln > 0 and 7 + ln <= len(v):
                if self.on_opus:
                    self.on_opus(v[7:7 + ln])


# ---------------- 抓包进程管理 ----------------

_CAPTURE_SH_BODY = """#!/bin/bash
# 由 siriremote/hci_voice.py 自动生成：以 root 跑 packetlogger，输出进 FIFO
FIFO="%(fifo)s"
P="%(pl)s"
[ -p "$FIFO" ] || { rm -f "$FIFO"; mkfifo "$FIFO"; chmod 666 "$FIFO"; }
echo $$ > %(pid)s
exec "$P" convert -s -f itpnhdflr > "$FIFO" 2>/dev/null
"""


def ensure_fifo(path=FIFO_PATH):
    try:
        st = os.stat(path)
        if stat.S_ISFIFO(st.st_mode):
            try:
                os.chmod(path, 0o666)
            except OSError:
                pass          # root daemon 建的，用户没权限改，但 666 本来就够读
            return
    except FileNotFoundError:
        pass
    try:
        os.unlink(path)
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError:
        pass
    os.mkfifo(path, 0o666)
    try:
        os.chmod(path, 0o666)
    except OSError:
        pass


def ensure_capture_script():
    body = _CAPTURE_SH_BODY % {"fifo": FIFO_PATH, "pl": PACKETLOGGER, "pid": CAPTURE_PID}
    try:
        old = open(CAPTURE_SH, encoding="utf-8").read()
    except OSError:
        old = None
    if old != body:
        with open(CAPTURE_SH, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(CAPTURE_SH, 0o755)


def capture_alive():
    try:
        pid = int(open(CAPTURE_PID).read().strip())
    except Exception:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                      # root 进程：存在，只是没权限发信号
    except OSError:
        return False


def launch_capture(info=None):
    """用管理员授权弹窗启动 root 抓包进程（osascript 会阻塞到抓包退出）。"""
    info = info or _info_stderr
    ensure_capture_script()
    prompt = "Siri 遥控器语音需要抓取蓝牙数据包（输入一次密码即可开始）"
    script = ('do shell script "/bin/bash %s" with administrator privileges with prompt "%s"'
              % (CAPTURE_SH, prompt))
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if r.returncode != 0:
        msg = (r.stderr or "").strip()
        if "User canceled" in msg or "-128" in msg:
            msg = "已取消授权，遥控器语音未启用"
        info("抓包启动失败: " + msg[:160])


class RemoteVoice(threading.Thread):
    """读 FIFO → 解析 ATT → 解码 Opus。

    mode="mic"  → 边解码边写进 BlackHole 2ch（遥控器变成系统麦克风，不转写）
    mode="text" → 攒 PCM，语音结束后交给 VoiceInput 转写并粘贴
    """

    def __init__(self, voice=None, info=None, fifo=FIFO_PATH, auto_capture=True,
                 mode="text", speaker=None, speaker_name="BlackHole 2ch"):
        super().__init__(daemon=True)
        self.voice = voice                  # VoiceInput 实例（text 模式用）
        self.info = info or _info_stderr
        self.fifo = fifo
        self.auto_capture = auto_capture
        self.mode = mode if mode in ("mic", "text") else "text"
        self.speaker = speaker
        self.speaker_name = speaker_name
        self._parser = VoiceStreamParser(self._on_start, self._on_opus, self._on_end)
        self._dec = None
        self._pcm = []
        self._fails = 0
        self.active = False

    # ---- 语音事件 ----
    def _on_start(self):
        if self._dec is None:
            try:
                self._dec = OpusDecoder()
            except Exception as e:
                self.info("opus 解码器不可用: %s" % e)
                return
        if self.mode == "mic" and self.speaker is None:
            try:
                self.speaker = BlackHoleSpeaker(self.speaker_name)
                self.info("● 遥控器麦克风开始 → 虚拟输入 %s" % self.speaker.device_name)
            except Exception as e:
                self.info("虚拟麦克风不可用: %s" % e)
        self.active = True
        self._pcm = []
        self._fails = 0
        if self.mode == "text":
            self.info("● 遥控器语音开始…")

    def _on_opus(self, opus):
        if self._dec is None or not self.active:
            return
        pcm = self._dec.decode(opus)
        if pcm is None:
            self._fails += 1
            return
        if self.mode == "mic":
            if self.speaker is not None:
                self.speaker.write_pcm16_16k(pcm)
        else:
            self._pcm.append(pcm)

    def _on_end(self):
        if not self.active:
            return
        self.active = False
        if self.mode == "mic":
            self.info("■ 遥控器语音结束（%d 帧解码失败）" % self._fails)
            return
        pcm = b"".join(self._pcm)
        self._pcm = []
        if not pcm:
            self.info("没有音频数据（解码失败 %d）" % self._fails)
            return
        import numpy as np
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        secs = len(audio) / OPUS_RATE
        if secs < MIN_SECONDS:
            self.info("语音太短（%.2fs），忽略" % secs)
            return
        peak = float(np.abs(audio).max())
        if peak < 1e-5:
            self.info("语音是静音的（%.1fs），忽略" % secs)
            return
        self.info("收到 %.2fs 语音（解码失败 %d 帧）→ 转写" % (secs, self._fails))
        if self.voice is None:
            return
        threading.Thread(target=self.voice._transcribe, args=(audio,), daemon=True).start()

    # ---- 主循环 ----
    def run(self):
        ensure_fifo(self.fifo)
        if self.auto_capture and not daemon_installed() and not capture_alive():
            self.info("正在启动蓝牙抓包（需要管理员授权一次）…")
            threading.Thread(target=launch_capture, args=(self.info,), daemon=True).start()
        while True:
            try:
                f = open(self.fifo, "r", encoding="utf-8", errors="replace", buffering=1)
            except OSError as e:
                self.info("打不开 FIFO: %s" % e)
                time.sleep(1)
                continue
            with f:
                for line in f:
                    try:
                        self._parser.feed_line(line)
                    except Exception:
                        pass
            time.sleep(0.2)
