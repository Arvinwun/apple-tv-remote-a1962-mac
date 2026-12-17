#!/bin/bash
# 一次性安装：把 packetlogger 抓包做成 root LaunchDaemon（开机常驻，主程序启动不再要密码）。
#
#   sudo bash mac/install_hci_daemon.sh
#
# 卸载：
#   sudo launchctl bootout system/com.arvin.siriremote.hci
#   sudo rm -f /Library/LaunchDaemons/com.arvin.siriremote.hci.plist
#   sudo rm -rf "/Library/Application Support/SiriRemoteHCI"
set -e
LABEL="com.arvin.siriremote.hci"
TARGET_DIR="/Library/Application Support/SiriRemoteHCI"
FIFO="$TARGET_DIR/hci.fifo"
PIDF="$TARGET_DIR/capture.pid"
PLIST_DST="/Library/LaunchDaemons/$LABEL.plist"
PL="/Applications/PacketLogger.app/Contents/Resources/packetlogger"

[ "$(id -u)" = "0" ] || { echo "需要 root：sudo bash $0" >&2; exit 1; }
[ -x "$PL" ] || { echo "找不到 $PL，先装 PacketLogger.app" >&2; exit 1; }

mkdir -p "$TARGET_DIR"
chmod 755 "$TARGET_DIR"
cat > "$TARGET_DIR/capture.sh" <<EOF
#!/bin/bash
# 由 install_hci_daemon.sh 生成：以 root 跑 packetlogger，输出写到 FIFO。
# 没有读者（主程序没开）时 packetlogger 阻塞在 FIFO open()，不耗 CPU；
# 读者退出后写端收到 SIGPIPE 退出，launchd (KeepAlive) 把它拉起来继续等。
FIFO="$FIFO"
PIDF="$PIDF"
PL="$PL"
[ -p "\$FIFO" ] || { rm -f "\$FIFO"; mkfifo "\$FIFO"; chmod 666 "\$FIFO"; }
echo \$\$ > "\$PIDF" 2>/dev/null
chmod 644 "\$PIDF" 2>/dev/null
exec "\$PL" convert -s -f itpnhdflr > "\$FIFO" 2>/dev/null
EOF
chmod 755 "$TARGET_DIR/capture.sh"
chown root:wheel "$TARGET_DIR/capture.sh"

cat > "$PLIST_DST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/bash</string>
		<string>$TARGET_DIR/capture.sh</string>
	</array>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
	<key>ThrottleInterval</key><integer>2</integer>
</dict>
</plist>
EOF
chmod 644 "$PLIST_DST"
chown root:wheel "$PLIST_DST"

launchctl bootout "system/$LABEL" 2>/dev/null || true
sleep 0.5
launchctl bootstrap system "$PLIST_DST"
launchctl enable "system/$LABEL" 2>/dev/null || true
echo "已安装并启动 $LABEL（FIFO=$FIFO）"
