#!/bin/bash
# 每日备份调度器（无 cron 环境的轮询实现）
# 目标时间：北京时间 04:30（服务器本地时区为 UTC，故显式指定 TZ=Asia/Shanghai）
# 前置依赖：Suwayomi 自动备份已改为北京时间 03:30（server.conf: backupTime=19:30 UTC）
# 逻辑：只要「已过 04:30」且「今日未备份」，就执行 —— 宕机/休眠错过能补跑
set -u
export TZ=Asia/Shanghai          # 之后所有 date 均按北京时间，日志/文件名/清单统一
LOG=/opt/backup/scheduler.log
MARK=/opt/backup/.last_run_date
PIDFILE=/opt/backup/scheduler.pid
TARGET_HM=04:30

# 单实例锁
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null; then
  echo "调度器已在运行 (PID $(cat "$PIDFILE"))"
  exit 0
fi
echo $$ > "$PIDFILE"
trap 'rm -f "$PIDFILE"' EXIT
trap 'rm -f "$PIDFILE"; exit 0' INT TERM HUP   # 收到 TERM 时真正退出，否则 kill 只删 pid 文件不结束进程

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

# 判定：今日是否需要备份（已过 04:30 且标记不是今天）
need_backup() {
  local hm today last
  hm=$(date +%H:%M); today=$(date +%F); last=""
  [ -f "$MARK" ] && last=$(cat "$MARK")
  [ "$last" != "$today" ] || return 1
  [[ "$hm" > "04:29" ]] || return 1
  return 0
}

log "调度器启动 (PID $$)，目标时间 $TARGET_HM（北京时间），支持错过补跑"

# 启动时若已过 04:30 且今日未备份，先给服务留出稳定时间再补跑
if need_backup; then
  log "启动时今日备份尚未执行，等待 120s 让服务稳定后补跑"
  sleep 120
fi

while true; do
  if need_backup; then
    today=$(date +%F)
    log "开始备份（当前 $(date '+%F %H:%M') 北京时间，今日未备份）"
    if bash /opt/backup/daily_backup.sh >> "$LOG" 2>&1; then
      echo "$today" > "$MARK"
      log "备份完成，已记录 $today"
    else
      log "备份有失败项，30 分钟后重试"
      sleep 1800
      continue
    fi
  fi
  sleep 50
done
