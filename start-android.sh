#!/bin/sh
# 校园公告监测器 - Android (Termux) 一键启动脚本
#
# 把 campus_watcher.py 与本文件放在同一目录，在 Termux 里执行：
#     sh start-android.sh          前台运行（Ctrl+C 停止）
#     sh start-android.sh bg       后台常驻运行（推荐）
#
# 从 /sdcard 运行时没有可执行权限，所以要用 sh 调用，不要 ./start-android.sh

cd "$(dirname "$0")" || exit 1

# 0) 若当前目录不可写（Android 11+ 上 /sdcard 常出现这种情况），
#    自动把程序搬到 Termux 家目录运行，data.json 才能正常保存
if ! touch .write_test 2>/dev/null; then
  echo "当前目录不可写，改为在 Termux 家目录运行..."
  mkdir -p "$HOME/campus_watcher"
  cp -f campus_watcher.py "$HOME/campus_watcher/" 2>/dev/null
  cp -f start-android.sh "$HOME/campus_watcher/" 2>/dev/null
  [ -f data.json ] && cp -f data.json "$HOME/campus_watcher/" 2>/dev/null
  cd "$HOME/campus_watcher" || exit 1
else
  rm -f .write_test
fi
echo "工作目录：$(pwd)"

# 1) 检查 Python
if ! command -v python >/dev/null 2>&1; then
  echo "未检测到 Python，正在安装..."
  pkg install -y python || { echo "安装失败，请手动执行：pkg install python"; exit 1; }
fi

# 2) Termux:API（系统通知依赖它，缺失不影响主功能）
if ! command -v termux-notification >/dev/null 2>&1; then
  echo "提示：未安装 Termux:API，将无法推送系统通知（检测与界面不受影响）。"
  echo "      补装：pkg install -y termux-api，并同时安装 Termux:API 这个 App（F-Droid）。"
fi

# 3) 防止锁屏后进程被系统回收
#    唤醒锁会让通知栏多一条 Termux 常驻通知。不想看到就用：WAKELOCK=0 sh start-android.sh bg
#    （代价：手机深度睡眠时轮询可能暂停，重新唤醒后会自动补检，不会漏）
if [ "${WAKELOCK:-1}" = "1" ] && command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
  echo "已申请 CPU 唤醒锁（想释放可执行 termux-wake-unlock）"
else
  echo "未申请唤醒锁：锁屏后轮询可能暂停，打开界面时会自动补检"
fi

echo "程序版本：$(python campus_watcher.py --version 2>/dev/null)"

# 4) 停掉可能残留的旧进程。否则新代码绑不到 8765，会飘到 8766，
#    而你打开的还是 8765 上跑着的旧程序 —— 表现为「更新了文件但版本没变」
if pgrep -f campus_watcher.py >/dev/null 2>&1; then
  echo "检测到旧进程，正在停止..."
  pkill -f campus_watcher.py
  sleep 2
fi

if [ "$1" = "bg" ]; then
  rm -f watcher.log
  echo "后台启动中..."
  nohup python campus_watcher.py --no-browser > watcher.log 2>&1 &
  PID=$!
  # 从启动日志里读真实端口（端口被占时程序会自动顺延）
  PORT=""
  i=0
  while [ $i -lt 15 ]; do
    i=$((i+1))
    sleep 1
    PORT=$(sed -n 's#.*127\.0\.0\.1:\([0-9][0-9]*\)/.*#\1#p' watcher.log 2>/dev/null | head -1)
    [ -n "$PORT" ] && break
  done
  [ -z "$PORT" ] && PORT=8765
  echo "已在后台运行（PID $PID），管理界面：http://127.0.0.1:$PORT/"
  command -v termux-open-url >/dev/null 2>&1 && termux-open-url "http://127.0.0.1:$PORT/"
  echo "  查看日志：tail -f watcher.log"
  echo "  停止程序：pkill -f campus_watcher.py"
else
  echo "启动中... 管理界面：http://127.0.0.1:8765/"
  exec python campus_watcher.py
fi
