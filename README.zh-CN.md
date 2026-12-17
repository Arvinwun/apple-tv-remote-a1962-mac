# Siri Remote → Mac

[English](README.md) | **简体中文**

把初代 Siri Remote（A1513 / A1962）当成 Mac 的鼠标、键盘和麦克风。

macOS 从 15 起移除了对初代遥控器的原生 HID 支持，官方没有任何可用入口。这个项目绕开系统驱动，
直接读遥控器的按键报文和触摸栅格，再合成成标准的鼠标/键盘事件。

基于 [open-appleremote](https://github.com/a-funk/open-appleremote) 的协议解码与手势引擎，
只把「读设备」和「写事件」两层换成了 macOS 实现。

## 能做什么

| 操作 | 默认行为 |
|---|---|
| 手指在触摸板上滑动 | 移动鼠标指针（带按压防飘、屏幕边界钳制） |
| 按下触摸板 | 左键单击，按住可拖拽 |
| Menu | 右键 |
| 播放/暂停 | Return |
| TV | 在 ChatGPT → WorkBuddy → Claude 之间轮换 |
| 音量 + / − | PageUp / PageDown |
| 麦克风键 | 按住：遥控器麦克风 → 虚拟麦克风（BlackHole 2ch），同时按住 ⌥ 触发当前 App 的按住说话；或本地转写 → 粘贴 |

全部可在菜单栏面板里改，改动即时生效。

## 技术要点

这台遥控器在 macOS 上没有任何公开接口，每条通道都是逆向出来的：

| 层 | 情况 |
|---|---|
| 按键 | macOS 把厂商报文 `0xFC` 重映射成 `0xFA`，只剩 2 字节位掩码（`click=0x80`、`menu=0x20`、`playpause=0x08`、`音量+=0x02`、`音量-=0x04`、`TV=0x01`、`Siri=0x10`） |
| 触摸 | 被系统注册成 `AppleMultitouchDevice`，只能通过私有框架 `MultitouchSupport` 读；设备对象每次枚举都是新包装，且 `MTDeviceGetDeviceID` 会 SIGBUS |
| 输出 | `CGEvent` 合成鼠标/键盘；音量在 macOS 26 上只认 `osascript`，系统定义键（NX_SYSDEFINED）已被封 |
| 唤醒 | 按键走 BLE HID 能自己重连，触摸走私有回调**不会**，必须自己重挂 |
| 麦克风 | HOGP 驱动层把音频丢掉（只剩 2 字节 `0xFA` 位掩码），CoreBluetooth 也看不到 HID 服务。用 PacketLogger 抓 HCI 日志、重组 ATT `0x0023` 通知（Opus 帧）才能拿到 — 详见 [`mac/README.md`](mac/README.md) |

细节和踩坑记录在 [`mac/README.md`](mac/README.md)，那份文档比这份长得多。

## 快速开始

```bash
git clone --recursive https://github.com/Arvinwun/apple-tv-remote-a1962-mac.git
cd apple-tv-remote-a1962-mac

python3 -m venv .venv
.venv/bin/python -m pip install hidapi pyobjc-framework-Quartz pyobjc-framework-AVFoundation \
    sounddevice numpy faster-whisper
```

配对（无线必需）：

1. Apple TV 断电，否则遥控器会连回电视
2. 遥控器按住 **Menu + 音量+** 约 5 秒
3. Mac：系统设置 → 蓝牙 → 选列表最下面那串十六进制地址

构建并启动菜单栏程序：

```bash
./mac/panel/build-app.sh
open SiriRemote.app
```

点菜单栏图标 → 「启动」。首次需要在 **系统设置 → 隐私与安全性 → 辅助功能** 里勾选 `SiriRemote.app`，
否则合成的事件会被系统静默丢弃。

命令行方式（不经 App）：

```bash
.venv/bin/python mac/siriremote.py keys            # 键盘模式
.venv/bin/python mac/siriremote.py keys --mouse    # 鼠标模式
.venv/bin/python mac/siriremote.py scan            # 只检查是否识别到遥控器
```

### 遥控器麦克风（可选，macOS）

把遥控器自带麦克风变成系统输入设备：

1. 安装 Apple 的 **Bluetooth Logging for macOS** 描述文件
   （<https://developer.apple.com/feedback-assistant/profiles-and-logs/> → Bluetooth for macOS，需要登录 Apple ID）。
   官方描述文件 3 天后自动移除——怎么做不过期的副本见 `mac/README.md`。
2. 安装 **PacketLogger.app**（*Additional Tools for Xcode* 的 `Hardware/` 目录）到 `/Applications`。
3. 安装 **BlackHole 2ch**（`brew install --cask blackhole-2ch`），系统输入选它。
4. 一次性装 root 常驻 daemon，之后抓包不再弹管理员密码：

   ```bash
   sudo bash mac/install_hci_daemon.sh
   ```

5. 开启：菜单栏面板 → 麦克风键 → **遥控器麦克风 → 系统麦克风**，或

   ```bash
   .venv/bin/python mac/siriremote.py keys --remote-voice --remote-voice-mode mic
   ```

`remote_voice_mode: "text"` 则把解出的音频交给 faster-whisper 转写并粘贴。

## 已知限制

- **遥控器麦克风需要上面这些前置**（蓝牙日志描述文件、PacketLogger、虚拟声卡）。没装的话语音输入会退回 Mac 自己的麦克风。
- **遥控器休眠后触摸层断电**，滑动唤不醒它，必须先按一下按钮。
- **合盖使用内置麦克风是静音的**（硬件停用），本地转写需要开盖、iPhone 连续互通或外接麦。
- 面积类传感器只有粗略分级，手掌误触过滤需要按个人手感标定。

## 目录

```
mac/
  siriremote.py        主程序（scan / watch / keys）
  live_mac.py          数据源：HID 按键 + MultitouchSupport 触摸
  pointer.py           指针合成（绝对坐标累加、边界钳制、按压防飘）
  voice.py             录音 → faster-whisper 转写 → 粘贴
  hci_voice.py         遥控器麦克风：PacketLogger 抓 HCI → ATT 0x0023 → Opus → BlackHole / whisper
  install_hci_daemon.sh  一次性安装 root LaunchDaemon（免密码抓包）
  config.json          配置（面板写入）
  panel/               菜单栏 App（Swift + WKWebView）与本地 HTTP 服务
  calibrate.py         方向标定
  slide_probe.py       滑动诊断（只读，可与主程序同时运行）
  mic_probe.py         麦克风通道验证
win/
  probe_win.py         Windows 侧通道探测
open-appleremote/      上游项目（submodule）
```

## 许可

MIT。上游 [open-appleremote](https://github.com/a-funk/open-appleremote) 同为 MIT。
