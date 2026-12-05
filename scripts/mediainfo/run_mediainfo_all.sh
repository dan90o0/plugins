#!/bin/bash
# 全库媒体信息补全：ffprobe 生成 mediainfo.json（两轮，第二轮补漏）-> 调 Strm Assistant 入库
#
# 用法：
#   export EMBY_API_KEY=<Emby API Key>        # 必填，Emby 后台 - 高级 - API 密钥
#   export STRM_TASK_ID=<计划任务 ID>          # 可选，Strm Assistant 的「持久化媒体信息」任务 ID
#   bash run_mediainfo_all.sh
#
# 任务 ID 获取：Emby 后台 → 计划任务 → 点开对应任务，地址栏 /scheduledtasks?taskId=xxx
set -u
cd "$(dirname "$0")" || exit 1

K="${EMBY_API_KEY:?请先 export EMBY_API_KEY=<Emby API Key>}"
T="${STRM_TASK_ID:-}"
LOG="${MEDIAINFO_LOG:-./mediainfo_all.log}"
PYTHON="${PYTHON:-python3}"

echo "==== $(date '+%F %T') 第 1 轮开始 ====" >>"$LOG"
$PYTHON ./mediainfo_all.py --workers 6 --probesize 800000 --timeout 60

echo "==== $(date '+%F %T') 第 1 轮结束，开始补漏 ====" >>"$LOG"
$PYTHON ./mediainfo_all.py --workers 4 --probesize 800000 --timeout 90

echo "==== $(date '+%F %T') 提取全部结束，触发插件入库 ====" >>"$LOG"
if [ -n "$T" ]; then
  sleep 3
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:8096/ScheduledTasks/Running/$T?api_key=$K")
  echo "==== $(date '+%F %T') 插件任务启动 HTTP=$code ====" >>"$LOG"
else
  echo "==== $(date '+%F %T') 未设置 STRM_TASK_ID，跳过触发入库 ====" >>"$LOG"
fi
