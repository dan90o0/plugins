#!/bin/bash
echo "停止全部服务..."
pkill -f "[s]cheduler.sh" && echo "  备份调度已停"
pkill -f "[c]loudflared tunnel run" && echo "  隧道已停"
pkill -f "[n]ginx: master process nginx -c /opt/gw" && echo "  网关已停"
cd /opt/mp-src && CONFIG_DIR=/opt/mp/config PATH=/opt/mp-src/.runtime/node/bin:$PATH \
  /opt/mp/venv/bin/python -m app.cli stop > /dev/null 2>&1 && echo "  MoviePilot 已停"
pkill -f "[/]opt/pansou/pansou" && echo "  pansou 已停"
pkill -f "[E]mbyServer" && echo "  Emby 已停"
/opt/suwayomi/stop.sh
echo "完成"
