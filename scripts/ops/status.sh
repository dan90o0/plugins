#!/bin/bash
echo "════════ 服务状态 $(date '+%F %T') ════════"
printf "%-14s %-8s %-10s %s\n" "服务" "PID" "内存" "端口/状态"
show() {
  local name="$1" pat="$2" port="$3"
  local pid rss code
  pid=$(pgrep -f "$pat" 2>/dev/null | head -1)
  if [ -n "$pid" ]; then
    rss=$(ps -o rss= -p "$pid" 2>/dev/null | awk '{printf "%.0fMB", $1/1024}')
    if [ -n "$port" ]; then
      code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 4 "http://127.0.0.1:$port/" 2>/dev/null)
      printf "%-14s %-8s %-10s :%s → %s\n" "$name" "$pid" "$rss" "$port" "$code"
    else
      printf "%-14s %-8s %-10s %s\n" "$name" "$pid" "$rss" "运行中"
    fi
  else
    printf "%-14s %-8s %-10s %s\n" "$name" "-" "-" "未运行"
  fi
}
show "Suwayomi"   "[S]uwayomi-Server.jar" 4567
show "Emby"       "[E]mbyServer"          8096
show "MoviePilot" "[M]oviePilot"            3000
show "pansou"     "[/]opt/pansou/pansou"  8888
show "qdav网关"   "[n]ginx: master proc"  8099
show "隧道"       "[c]loudflared tunnel run" ""
show "备份调度"   "[s]cheduler.sh"        ""
echo
echo "────── 资源 ──────"
awk '{printf "内存 已用 %.0fMB / 上限 %.0fMB\n", $1/1048576, '"$(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo 0)"'/1048576}' /sys/fs/cgroup/memory.current 2>/dev/null
df -h / | tail -1 | awk '{printf "磁盘 可用 %s\n", $4}'
echo
echo "────── 公网 ──────"
# 需要外网探活时先 export DOMAIN_SUFFIX=example.com，子域名为 manga/emby/mp/qdav
if [ -n "${DOMAIN_SUFFIX:-}" ]; then
  for h in manga emby mp qdav; do
    code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 12 "https://$h.$DOMAIN_SUFFIX/" 2>/dev/null)
    printf "  %-8s %s\n" "$h" "${code:-超时}"
  done
else
  echo "  (未设置 DOMAIN_SUFFIX，跳过)"
fi
echo
echo "────── 备份 ──────"
tail -2 /opt/backup/backup.log 2>/dev/null || echo "  (无记录)"
