#!/bin/sh
# 开机自启脚本：配合 Termux:Boot 使用，手机重启后自动拉起监测程序
#
# 安装：
#   1) F-Droid 安装 Termux:Boot App（装完打开一次即可）
#   2) mkdir -p ~/.termux/boot
#   3) cp termux-boot.sh ~/.termux/boot/ && chmod +x ~/.termux/boot/termux-boot.sh
#   4) 记得把 Termux 加入电池优化白名单，否则开机后可能被系统杀掉
#
# 注意：Termux:Boot 只在「开机」时触发，不是进程被杀后的自动重启。

sleep 25   # 等系统网络和存储就绪

command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock

cd "$HOME/campus_watcher" || exit 1

# 避免重复启动
if pgrep -f campus_watcher.py >/dev/null 2>&1; then
  exit 0
fi

nohup python campus_watcher.py --no-browser > watcher.log 2>&1 &
