#!/bin/bash
# 一键启动：Suwayomi + Emby + MoviePilot + pansou + qdav网关 + 隧道 + 备份调度
LOG=/var/log/startall.log
mkdir -p "$(dirname "$LOG")" 2>/dev/null
exec >> "$LOG" 2>&1
echo "[$(date '+%F %T')] ===== start-all ====="

start_if() {
  local name="$1" pattern="$2" cmd="$3"
  if pgrep -f "$pattern" > /dev/null 2>&1; then
    echo "  $name 已在运行"
  else
    echo "  $name 启动中..."
    setsid bash -c "$cmd" > /dev/null 2>&1 < /dev/null &
  fi
}

echo ">>> 1/7 Suwayomi"
start_if "Suwayomi" "[S]uwayomi-Server.jar" "/opt/suwayomi/start.sh"
for i in $(seq 1 20); do
  sleep 2
  curl -s -o /dev/null --max-time 3 http://127.0.0.1:4567/ 2>/dev/null && break
done

echo ">>> 2/7 Emby"
start_if "Emby" "[E]mbyServer" "/opt/emby/start.sh"
for i in $(seq 1 25); do
  sleep 2
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 http://127.0.0.1:8096/System/Info/Public 2>/dev/null)
  [ "$code" = "200" ] && break
done

echo ">>> 3/7 pansou"
start_if "pansou" "[/]opt/pansou/pansou" "/opt/pansou/start.sh"
for i in $(seq 1 10); do
  sleep 1
  curl -s -o /dev/null --max-time 3 http://127.0.0.1:8888/api/health 2>/dev/null && break
done

echo ">>> 4/7 MoviePilot"
if pgrep -f "[M]oviePilot" > /dev/null 2>&1; then
  echo "  MoviePilot 已在运行"
else
  echo "  MoviePilot 启动中（约 60s）..."
  cd /opt/mp-src && \
    CONFIG_DIR=/opt/mp/config PATH=/opt/mp-src/.runtime/node/bin:$PATH \
    setsid /opt/mp/venv/bin/python -m app.cli start > /var/log/mp/start.log 2>&1 < /dev/null &
  for i in $(seq 1 40); do
    sleep 3
    code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 "http://127.0.0.1:3000/" 2>/dev/null)
    [ "$code" = "200" ] && break
  done
fi

echo ">>> 5/7 qdav 网关"
if pgrep -f "[n]ginx: master process nginx -c /opt/gw" > /dev/null 2>&1; then
  echo "  网关已在运行"
else
  # 重启容器后残留的 pid 文件会让 nginx 报错，先清理
  if [ -f /opt/gw/nginx.pid ] && ! kill -0 "$(cat /opt/gw/nginx.pid 2>/dev/null)" 2>/dev/null; then
    rm -f /opt/gw/nginx.pid
  fi
  mkdir -p /opt/gw/logs
  nginx -c /opt/gw/nginx.conf 2>/dev/null && echo "  网关已启动"
fi

echo ">>> 6/7 Cloudflare 隧道"
start_if "隧道" "[c]loudflared tunnel run" "/opt/cf/cloudflared tunnel run suwayomi > /opt/cf/tunnel.log 2>&1"

echo ">>> 7/7 备份调度器"
start_if "备份调度" "[s]cheduler.sh" "/opt/backup/scheduler.sh"

echo
echo "===== 状态 ====="
/opt/status.sh
