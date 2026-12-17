"""传感器探针：看初代 Siri Remote 的加速度计/陀螺仪能不能读出数据。

背景：遥控器在 macOS 上暴露了两个 usage page 0x20（HID Sensor）的集合：
`32/66` 和 `32/224`。之前整体监听时这两个是 0 包，
但 HID 传感器通常需要先通过 feature report 设置上报间隔/使能，不会自己推。

用法：
    .venv/bin/python mac/sensor_probe.py [监听秒数]

运行后请**拿起遥控器晃一晃、翻转几下**，再看输出。
"""
import sys
import time

import hid

APPLE, GEN1 = 0x4C, 0x26D
SENSOR_PAGE = 0x20


def sensor_collections():
    return [d for d in hid.enumerate()
            if d.get("vendor_id") == APPLE and d.get("product_id") == GEN1
            and d.get("usage_page") == SENSOR_PAGE]


def wait_for_device(timeout=180):
    """等遥控器醒来（休眠时集合数为 0）。"""
    started = time.monotonic()
    last_note = 0
    while time.monotonic() - started < timeout:
        cols = sensor_collections()
        if cols:
            return cols
        if time.monotonic() - last_note > 5:
            last_note = time.monotonic()
            print("  等待遥控器…（按一下任意键唤醒）", flush=True)
        time.sleep(0.5)
    return []


def try_feature(dev, name):
    """试几个常见 report id，看有没有 feature 通道能配置传感器。"""
    for rid in (0x00, 0x01, 0x02, 0xBB):
        for size in (8, 16, 39, 64):
            try:
                data = dev.get_feature_report(rid, size)
            except Exception:
                continue
            if data:
                print("    feature id=0x%02X size=%-3d -> %s" % (
                    rid, size, bytes(data)[:16].hex()), flush=True)
                break


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 25.0
    print("=== 传感器探针 ===", flush=True)
    cols = wait_for_device()
    if not cols:
        print("没等到遥控器。先按一下键唤醒再跑。", flush=True)
        return 1

    print("找到 %d 个 Sensor 集合：" % len(cols), flush=True)
    for d in cols:
        print("  usage=%s/%s  iface=%s" % (d.get("usage_page"), d.get("usage"),
                                          d.get("interface_number")), flush=True)

    devs = []
    for d in cols:
        dev = hid.device()
        try:
            dev.open_path(d["path"])
        except Exception as e:
            print("  usage=%s/%s 打不开：%s" % (d.get("usage_page"), d.get("usage"), e), flush=True)
            continue
        name = "usage=%s/%s" % (d.get("usage_page"), d.get("usage"))
        print("  已打开 %s，试 feature 通道…" % name, flush=True)
        try_feature(dev, name)
        devs.append((name, dev))

    if not devs:
        print("没有可用的传感器集合。", flush=True)
        return 1

    print("\n监听 %.0f 秒 —— 现在拿起遥控器**晃一晃、翻转几下、轻敲桌面**。" % seconds, flush=True)
    stats = {name: {} for name, _ in devs}
    samples = {name: {} for name, _ in devs}
    started = time.monotonic()
    last_report = started

    while time.monotonic() - started < seconds:
        got = False
        for name, dev in devs:
            try:
                data = dev.read(64, 100)
            except Exception:
                continue
            if not data:
                continue
            got = True
            b = bytes(data)
            n = len(b)
            stats[name][n] = stats[name].get(n, 0) + 1
            if n not in samples[name]:
                samples[name][n] = b[:24].hex()
        if got:
            last_report = time.monotonic()
        else:
            time.sleep(0.02)

    print("\n" + "=" * 66, flush=True)
    total = 0
    for name, _ in devs:
        print(name, flush=True)
        if not stats[name]:
            print("   0 包（静默）", flush=True)
            continue
        for n, cnt in sorted(stats[name].items()):
            total += cnt
            print("   %-3d 字节 × %-6d 样例 %s" % (n, cnt, samples[name][n]), flush=True)

    print("=" * 66, flush=True)
    if total == 0:
        print("=> 没有任何数据。")
        print("   可能：① 摇晃时遥控器仍在省电模式；② 传感器只在 tvOS 游戏场景下才被打开；")
        print("        ③ macOS 的 HOGP 驱动没把 Sensor 集合的输入报告暴露出来（和音频 payload 一样被吞）。")
    else:
        print("=> 收到 %d 个包，说明传感器可用。" % total)

    for _, dev in devs:
        try:
            dev.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
