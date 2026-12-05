#!/bin/bash
# 统一备份：Emby + MoviePilot + Suwayomi → 坚果云
# v2：数据库改为 SQLite 一致性快照（.backup），不再打包 -wal/-shm，并生成 .backupinfo.json 清单
# 用法：daily_backup.sh [--no-upload]
set -u
. /opt/backup/webdav.conf

STAGE=/opt/backup/staging
SNAP=$STAGE/.snap
LOG=/opt/backup/backup.log
DATE=$(date +%Y%m%d-%H%M%S)
STAMP=$(date '+%F %T')
UPLOAD=1
[ "${1:-}" = "--no-upload" ] && UPLOAD=0

mkdir -p "$STAGE"

log() { echo "[$STAMP] $*" | tee -a "$LOG"; }

# ---------- 数据库快照 ----------
# 返回 "成功数 跳过数 失败数"
snapshot_dbs() {
  local root="$1" snap="$2" n=0 sk=0 fail=0 db rel st
  rm -rf "$snap"; mkdir -p "$snap"
  if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "0 0 99"; return
  fi
  while IFS= read -r db; do
    [ -z "$db" ] && continue
    rel="${db#$root/}"
    if [ ! -s "$db" ]; then
      sk=$((sk+1)); SKIPPED="$SKIPPED$rel,"
      continue
    fi
    mkdir -p "$snap/$(dirname "$rel")"
    if sqlite3 "$db" ".backup '$snap/$rel'" 2>>"$LOG"; then
      # .backup 会沿袭源库的 WAL 模式，切回单文件，确保快照自洽
      jm=$(sqlite3 "$snap/$rel" "PRAGMA journal_mode=DELETE;" 2>/dev/null | head -1)
      if [ "$jm" = "delete" ]; then
        rm -f "$snap/$rel-wal" "$snap/$rel-shm"
      else
        log "    警告：$rel 未能切回 DELETE 模式($jm)"
      fi
      st=$(sqlite3 "$snap/$rel" "PRAGMA quick_check;" 2>/dev/null | head -1)
      if [ "$st" != "ok" ]; then
        log "    快照校验失败 $rel ($st)"
        rm -f "$snap/$rel"; fail=$((fail+1)); continue
      fi
      n=$((n+1))
    else
      log "    快照失败 $rel"
      fail=$((fail+1))
    fi
  done < <(find "$root" -type f -name '*.db' -not -path '*/logs/*' 2>/dev/null)
  echo "$n $sk $fail $SKIPPED"
}

# ---------- 打包 ----------
# $1 源根 $2 快照目录(可空) $3 输出 $4... 额外 exclude
pack() {
  local root="$1" snap="$2" out="$3"; shift 3
  local tmp="$out.tar" ex=()
  for e in "$@"; do ex+=(--exclude="$e"); done
  tar -cf "$tmp" -C "$root" --exclude='*.db' --exclude='*.db-wal' \
      --exclude='*.db-shm' --exclude='*.db-journal' "${ex[@]}" . 2>/dev/null
  if [ -n "$snap" ] && [ -d "$snap" ]; then
    tar -rf "$tmp" -C "$snap" . 2>/dev/null   # 追加（此命令不受上面的 exclude 影响）
  fi
  gzip -6 -c "$tmp" > "$out" && rm -f "$tmp"
}

log "===== 开始每日备份 ====="

# ---------- 1. Emby ----------
if [ -d /opt/emby/programdata ]; then
  log "Emby：数据库快照..."
  SKIPPED=""
  read -r n sk fail SKIPPED <<< "$(snapshot_dbs /opt/emby/programdata "$SNAP/emby")"
  SE=$SNAP/emby; MODE=snapshot
  if [ "$fail" -gt 0 ] || [ "$n" -eq 0 ]; then
    log "  快照异常(成功$n 失败$fail)，回退为原始文件打包"
    SE=""; MODE=raw
  else
    log "  快照完成：$n 个库，跳过空库 $sk 个"
  fi
  if [ -n "$SE" ]; then
    python3 /opt/backup/mkmanifest.py --target emby --source /opt/emby/programdata \
      --snap "$SE" --out "$SE/.backupinfo.json" --app-version "4.8.11.0" \
      --mode "$MODE" --skipped "$SKIPPED" >>"$LOG" 2>&1
  fi
  F="$STAGE/emby-config-$DATE.tar.gz"
  pack /opt/emby/programdata "$SE" "$F" \
    ./metadata ./cache ./logs ./transcoding-temp
  log "  emby: $(du -h "$F" | cut -f1) [$MODE]"
else
  log "  跳过 Emby（目录不存在）"
fi

# ---------- 2. MoviePilot ----------
if [ -d /opt/mp/config ]; then
  log "MoviePilot：数据库快照..."
  SKIPPED=""
  read -r n sk fail SKIPPED <<< "$(snapshot_dbs /opt/mp/config "$SNAP/mp")"
  SM=$SNAP/mp; MODE=snapshot
  if [ "$fail" -gt 0 ] || [ "$n" -eq 0 ]; then
    log "  快照异常(成功$n 失败$fail)，回退为原始文件打包"
    SM=""; MODE=raw
  else
    log "  快照完成：$n 个库，跳过空库 $sk 个"
  fi
  if [ -n "$SM" ]; then
    python3 /opt/backup/mkmanifest.py --target moviepilot --source /opt/mp/config \
      --snap "$SM" --out "$SM/.backupinfo.json" --app-version "v2.15.6" \
      --mode "$MODE" --skipped "$SKIPPED" >>"$LOG" 2>&1
  fi
  F="$STAGE/moviepilot-config-$DATE.tar.gz"
  pack /opt/mp/config "$SM" "$F" \
    ./logs ./cache ./.cache ./temp '*.log' '*.bak-*' '*.pre-fix' '*.snapshot' '__pycache__'
  log "  mp: $(du -h "$F" | cut -f1) [$MODE]"
else
  log "  跳过 MP（目录不存在）"
fi

# ---------- 3. Suwayomi ----------
SB=/root/.local/share/Tachidesk
LATEST=$(ls -t $SB/backups/*.tachibk 2>/dev/null | head -1)
if [ -n "$LATEST" ]; then
  AGE_H=$(( ( $(date +%s) - $(stat -c %Y "$LATEST") ) / 3600 ))
  log "复制 Suwayomi 备份: $(basename "$LATEST")（${AGE_H} 小时前生成）"
  [ "$AGE_H" -ge 6 ] && log "  警告：Suwayomi 备份已 ${AGE_H} 小时未更新，请检查其定时备份"
  cp "$LATEST" "$STAGE/suwayomi-config-$DATE.tachibk"
  log "  suwayomi: $(du -h "$STAGE/suwayomi-config-$DATE.tachibk" | cut -f1)"
else
  log "无 .tachibk，直接打包数据目录..."
  tar -czf "$STAGE/suwayomi-config-$DATE.tar.gz" -C "$SB" \
    --exclude='backups' --exclude='logs' . 2>/dev/null
  log "  suwayomi(tar): $(du -h "$STAGE/suwayomi-config-$DATE.tar.gz" | cut -f1)"
fi

TOTAL=$(find "$STAGE" -maxdepth 1 -type f \( -name '*.tar.gz' -o -name '*.tachibk' \) -exec du -cb {} + 2>/dev/null | tail -1 | cut -f1)
log "本次待传总量: $(( ${TOTAL:-0}/1024/1024 )) MB"

if [ "$UPLOAD" -eq 0 ]; then
  log "== --no-upload：跳过上传，产物保留在 $STAGE =="
  exit 0
fi

# ---------- 4. 上传 ----------
U="${WEBDAV_USER}:${WEBDAV_PASS}"
BASE="${WEBDAV_URL%/}${WEBDAV_REMOTE}"

mkcol() {
  local d="$1" code
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 30 -u "$U" -X MKCOL "$BASE$d/")
  [ "$code" = "201" ] || [ "$code" = "405" ] || log "    MKCOL $d -> $code"
}

for sub in /emby /moviepilot /suwayomi; do
  mkcol "$sub"
done

OK=0; FAIL=0
for f in "$STAGE"/*; do
  [ -f "$f" ] || continue
  bn=$(basename "$f")
  case "$bn" in
    emby-*)      sub=/emby ;;
    moviepilot-*) sub=/moviepilot ;;
    suwayomi-*)  sub=/suwayomi ;;
    *)           sub="" ;;
  esac
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 300 -u "$U" \
    -T "$f" "$BASE$sub/$bn")
  if [ "$code" = "201" ] || [ "$code" = "204" ] || [ "$code" = "200" ]; then
    log "  上传成功 $sub/$bn ($code)"
    OK=$((OK+1))
  else
    log "  上传失败 $sub/$bn ($code)"
    FAIL=$((FAIL+1))
  fi
done

# ---------- 5. 清理本地 ----------
if [ "$FAIL" -eq 0 ]; then
  find "$STAGE" -maxdepth 1 -type f -delete
  log "  本地 staging 已清理"
else
  log "  有失败项，保留 staging 供下次重试"
fi
rm -rf "$SNAP"

# ---------- 6. 远端轮转（每组保留 14 份）----------
ROTATE() {
  local sub="$1" xml list n old code
  xml=$(curl -s --max-time 60 -u "$U" -X PROPFIND -H "Depth: 1" "$BASE$sub/" 2>/dev/null)
  list=$(echo "$xml" \
    | awk 'BEGIN{RS="</[a-zA-Z]*:?response>"} /getcontentlength>[1-9]/ {
        if (match($0, /href>[^<]+/)) { s=substr($0, RSTART+5, RLENGTH-5); gsub(/^.*\//, "", s); print s }
      }')
  n=$(echo "$list" | grep -c . 2>/dev/null || echo 0)
  if [ "$n" -gt 14 ]; then
    echo "$list" | sort | head -n $((n-14)) | while read -r old; do
      [ -z "$old" ] && continue
      code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 30 -u "$U" -X DELETE "$BASE$sub/$old")
      log "  轮转删除 $sub/$old ($code)"
    done
  fi
}

ROTATE /emby
ROTATE /moviepilot
ROTATE /suwayomi

log "===== 备份结束：成功 $OK，失败 $FAIL ====="
exit $([ "$FAIL" -eq 0 ] && echo 0 || echo 1)
