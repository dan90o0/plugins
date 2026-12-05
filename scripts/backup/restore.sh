#!/bin/bash
# =============================================================
# restore.sh —— 备份恢复工具  v1.0
# 配合 daily_backup.sh 使用，支持 emby / mp / suwayomi
#
# 设计原则：
#   1. 默认 dry-run，只看不动；真正执行要加 --apply
#   2. 恢复前自动快照当前状态，出问题可退回
#   3. 启动失败自动回滚（--no-auto-rollback 可关）
#   4. 不用 cd + 相对路径解包（本机 proot 环境下会失败），
#      一律 tar -C 绝对路径
# =============================================================
set -uo pipefail

BK=/opt/backup
LOG=$BK/restore.log
CONF=$BK/webdav.conf
TS=$(date +%Y%m%d-%H%M%S)
WORK=/tmp/restore-$TS

TARGET=""
PKG=""
REMOTE_NAME=""
LATEST=0
APPLY=0
YES=0
ONLY=""
DO_SNAPSHOT=1
AUTO_ROLLBACK=1
DO_LIST=0
SVC=1

log()  { echo "[$(date '+%F %T')] $*" | tee -a "$LOG" 2>/dev/null || echo "$*"; }
die()  { log "✗ 错误：$*"; exit 1; }
warn() { log "⚠ $*"; }
ok()   { log "✓ $*"; }

usage() {
cat <<'EOF'
用法: restore.sh --target <emby|mp|suwayomi> [选项]

  包来源（三选一）
    --latest                从坚果云取该目标最新一份
    --remote <文件名>       从坚果云取指定文件
    --file <本地路径>       使用本地包

  执行控制
    --apply                 真正执行（默认只做校验和预演）
    --yes                   跳过确认倒计时
    --only <p1,p2>          只恢复指定文件，如 data/library.db
    --no-snapshot           跳过恢复前快照（不建议）
    --no-auto-rollback      启动失败时不自动回滚
    --no-service            只写文件，不启停服务（调试用）
    --root <目录>           覆盖目标目录（调试用）
    --list                  列出远端可用的备份

  示例
    restore.sh --target emby --list
    restore.sh --target emby --latest                 # 预演
    restore.sh --target emby --latest --apply         # 真做
    restore.sh --target mp --latest --only user.db --apply
EOF
}

# ---------- 参数解析 ----------
while [ $# -gt 0 ]; do
  case "$1" in
    --target)   TARGET="$2"; shift 2 ;;
    --file)     PKG="$2"; shift 2 ;;
    --remote)   REMOTE_NAME="$2"; shift 2 ;;
    --latest)   LATEST=1; shift ;;
    --apply)    APPLY=1; shift ;;
    --yes)      YES=1; shift ;;
    --only)     ONLY="$2"; shift 2 ;;
    --no-snapshot) DO_SNAPSHOT=0; shift ;;
    --no-auto-rollback) AUTO_ROLLBACK=0; shift ;;
    --no-service) SVC=0; shift ;;
    --root)     ROOT_OVERRIDE="$2"; shift 2 ;;
    --list)     DO_LIST=1; shift ;;
    -h|--help)  usage; exit 0 ;;
    *) die "未知参数：$1（-h 看用法）" ;;
  esac
done

[ -z "$TARGET" ] && { usage; exit 1; }

case "$TARGET" in
  emby)     DEF_ROOT=/opt/emby/programdata; PORT=8096; PROBE=/System/Info/Public; EXT=tar.gz ;;
  mp)       DEF_ROOT=/opt/mp/config;        PORT=3000; PROBE=/;                     EXT=tar.gz ;;
  suwayomi) DEF_ROOT=/root/.local/share/Tachidesk; PORT=4567; PROBE=/;             EXT=tachibk ;;
  *) die "target 只能是 emby / mp / suwayomi" ;;
esac
ROOT="${ROOT_OVERRIDE:-$DEF_ROOT}"

# ---------- 坚果云 ----------
[ -f "$CONF" ] && . "$CONF"
BASE="${WEBDAV_URL%/}${WEBDAV_REMOTE}"
# 远端 href 带完整路径前缀（如 /dav/...），下载时只取协议+域名，避免 /dav/dav 重复
DL_BASE=$(echo "$WEBDAV_URL" | sed -E 's#^(https?://[^/]+).*#\1#')
DAV_USER="${WEBDAV_USER:-}"; DAV_PASS="${WEBDAV_PASS:-}"
REMOTE_DIR="${WEBDAV_REMOTE%/}/$([ "$TARGET" = mp ] && echo moviepilot || echo $TARGET)"

dav_list() {
  [ -z "$DAV_USER" ] && die "缺少 WebDAV 配置"
  curl -s --max-time 40 -u "$DAV_USER:$DAV_PASS" -X PROPFIND -H "Depth: 1" "${WEBDAV_URL%/}${REMOTE_DIR}/" \
    | python3 -c "
import sys
import xml.etree.ElementTree as ET
raw = sys.stdin.read()
try:
    root = ET.fromstring(raw)
except Exception:
    sys.exit(0)
rows = []
for r in root.iter():
    if r.tag.split('}')[-1] != 'response':
        continue
    h = ''; sz = ''
    for c in r.iter():
        t = c.tag.split('}')[-1]
        if t == 'href' and not h:
            h = (c.text or '').strip()
        elif t == 'getcontentlength' and not sz:
            sz = (c.text or '').strip()
    if h.endswith('.${EXT}'):
        rows.append((h, sz))
for h, sz in sorted(rows, key=lambda x: x[0]):
    print(sz + '\t' + h)
"
}

if [ "$DO_LIST" = 1 ]; then
  log "远端目录：${REMOTE_DIR}"
  n=0
  while IFS=$'\t' read -r sz p; do
    [ -z "$p" ] && continue
    n=$((n+1))
    human=""
    [ -n "$sz" ] && human=$(numfmt --to=iec "$sz" 2>/dev/null || echo "${sz}B")
    printf "  %2d) %-46s %s\n" "$n" "$(basename "$p")" "$human"
  done < <(dav_list | tail -20)
  exit 0
fi

log "==================== restore $TARGET ===================="
log "模式：$( [ "$APPLY" = 1 ] && echo '真实执行' || echo '预演（dry-run）' )"
log "目标目录：$ROOT"

# ---------- 取包 ----------
mkdir -p "$WORK" || die "无法创建临时目录 $WORK"

if [ -n "$PKG" ]; then
  [ -f "$PKG" ] || die "本地包不存在：$PKG"
  ok "使用本地包：$PKG（$(du -h "$PKG" | cut -f1)）"
elif [ "$LATEST" = 1 ] || [ -n "$REMOTE_NAME" ]; then
  if [ -n "$REMOTE_NAME" ]; then
    rp="$REMOTE_DIR/$REMOTE_NAME"
  else
    rp=$(dav_list | tail -1 | cut -f2)
    [ -z "$rp" ] && die "远端 $REMOTE_DIR 下没有备份"
  fi
  PKG="$WORK/$(basename "$rp")"
  log "下载：$rp"
  code=$(curl -s -w '%{http_code}' --max-time 600 -u "$DAV_USER:$DAV_PASS" -o "$PKG" "$DL_BASE$rp")
  [ "$code" = "200" ] || die "下载失败 HTTP $code"
  ok "已下载 $(du -h "$PKG" | cut -f1)"
else
  usage; exit 1
fi

# ---------- 解到暂存区并校验 ----------
STAGE="$WORK/stage"
mkdir -p "$STAGE"

if [ "$EXT" = tachibk ]; then
  log "Suwayomi 备份是 tachibk 归档，跳过解包校验"
else
  log "解包到暂存区…"
  if ! tar xzf "$PKG" -C "$STAGE" 2>>"$LOG"; then
    die "解包失败（tar -C 报错，详见 $LOG）"
  fi
  ok "解包完成，$(find "$STAGE" -type f | wc -l) 个文件"

  MF="$STAGE/.backupinfo.json"
  if [ -f "$MF" ]; then
    ok "找到清单 .backupinfo.json"
    python3 - "$MF" "$STAGE" <<'PY' 2>&1 | tee -a "$LOG"
import json, sys, hashlib, os
mf, stage = sys.argv[1], sys.argv[2]
d = json.load(open(mf))
print("  备份时间:", d.get("created_at"))
print("  应用版本:", d.get("app_version"))
print("  统计:", json.dumps(d.get("stats", {}), ensure_ascii=False))
bad = []
for x in d.get("databases", []):
    p = os.path.join(stage, x["path"])
    if not os.path.exists(p):
        bad.append(x["path"] + " (缺失)"); continue
    h = hashlib.sha256(open(p, "rb").read()).hexdigest()
    if h != x.get("sha256"):
        bad.append(x["path"] + " (sha256 不符)")
print("  校验:", "全部通过" if not bad else "失败 " + ", ".join(bad))
sys.exit(1 if bad else 0)
PY
    [ "${PIPESTATUS[0]}" -ne 0 ] && die "包校验未通过，停止（详见 $LOG）"
  else
    warn "旧格式包：没有 .backupinfo.json，无法校验 sha256"
    if find "$STAGE" -name '*.db-wal' | grep -q .; then
      warn "包含 -wal/-shm，恢复时三者必须一起还原，否则会丢最近事务"
    fi
  fi

  # 完整性快检
  while read -r db; do
    [ -z "$db" ] && continue
    r=$(sqlite3 "$db" "PRAGMA quick_check;" 2>&1 | head -1)
    rel="${db#$STAGE/}"
    [ "$r" = "ok" ] || warn "库 $rel quick_check = $r"
  done < <(find "$STAGE" -name '*.db' -size +0 2>/dev/null)
  ok "数据库完整性检查完毕"
fi

# ---------- 恢复范围 ----------
MEMBERS=()
if [ -n "$ONLY" ]; then
  IFS=',' read -ra parts <<< "$ONLY"
  for p in "${parts[@]}"; do
    p="$(echo "$p" | xargs)"; p="${p#./}"
    [ -z "$p" ] && continue
    if [ "$EXT" = tachibk ]; then die "--only 不适用于 tachibk"; fi
    tar tzf "$PKG" "./$p" >/dev/null 2>&1 || die "包内不存在：./$p"
    MEMBERS+=("./$p")
  done
  log "限定恢复 ${#MEMBERS[@]} 个文件：${MEMBERS[*]}"
else
  log "恢复整包内容"
fi

# ---------- 计划 ----------
echo
log "-------- 执行计划 --------"
log "1) 停服务：$TARGET"
[ "$DO_SNAPSHOT" = 1 ] && log "2) 快照当前状态 → $BK/pre-restore-$TARGET-$TS.tar.gz"
log "3) 写入：$ROOT"
log "4) 启动服务并等待 :$PORT 就绪"
log "5) 比对条目数 / 完整性"
[ "$AUTO_ROLLBACK" = 1 ] && log "   （启动失败将自动回滚到步骤 2 的快照）"
echo

if [ "$APPLY" != 1 ]; then
  ok "预演结束，未改动任何文件。确认无误后加 --apply 执行。"
  log "暂存区保留在：$STAGE"
  exit 0
fi

if [ "$YES" != 1 ]; then
  echo -n "3 秒后开始，Ctrl-C 取消… "
  for i in 3 2 1; do echo -n "$i "; sleep 1; done; echo
fi

# ---------- 服务控制 ----------
stop_svc() {
  [ "$SVC" = 1 ] || { log "跳过停服务（--no-service）"; return 0; }
  case "$TARGET" in
    emby)
      p=$(pgrep -x EmbyServer | head -1)
      [ -z "$p" ] && { log "Emby 未在运行"; return 0; }
      kill -TERM "$p"
      for i in $(seq 1 30); do sleep 1; kill -0 "$p" 2>/dev/null || { ok "Emby 已停止(${i}s)"; return 0; }; done
      kill -9 "$p"; sleep 2; warn "Emby 强制停止" ;;
    mp)
      p=$(pgrep -f "[M]oviePilot" | head -1)
      [ -z "$p" ] && { log "MoviePilot 未在运行"; return 0; }
      kill -TERM "$p"
      for i in $(seq 1 30); do sleep 1; kill -0 "$p" 2>/dev/null || { ok "MoviePilot 已停止(${i}s)"; return 0; }; done
      kill -9 "$p"; sleep 2; warn "MoviePilot 强制停止" ;;
    suwayomi)
      p=$(pgrep -f "[S]uwayomi-Server.jar" | head -1)
      [ -z "$p" ] && { log "Suwayomi 未在运行"; return 0; }
      kill -TERM "$p"
      for i in $(seq 1 20); do sleep 1; kill -0 "$p" 2>/dev/null || { ok "Suwayomi 已停止"; return 0; }; done ;;
  esac
}

start_svc() {
  [ "$SVC" = 1 ] || { log "跳过启服务（--no-service）"; return 0; }
  case "$TARGET" in
    emby)
      log "启动 Emby…"
      setsid bash /opt/emby/start.sh > /tmp/emby_restore_boot.log 2>&1 < /dev/null &
      for i in $(seq 1 40); do
        sleep 3
        c=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:8096/System/Info/Public" 2>/dev/null)
        [ "$c" = "200" ] && { ok "Emby 就绪(${i}0s)"; return 0; }
      done
      return 1 ;;
    mp)
      log "启动 MoviePilot（约 60s）…"
      ( cd /opt/mp-src && CONFIG_DIR=/opt/mp/config PATH=/opt/mp-src/.runtime/node/bin:$PATH \
        setsid /opt/mp/venv/bin/python -m app.cli start > /var/log/mp/start.log 2>&1 < /dev/null & )
      for i in $(seq 1 60); do
        sleep 3
        c=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:3000/" 2>/dev/null)
        [ "$c" = "200" ] && { ok "MoviePilot 就绪(${i}×3s)"; return 0; }
      done
      return 1 ;;
    suwayomi)
      log "启动 Suwayomi…"
      setsid bash /opt/suwayomi/start.sh > /tmp/suwayomi_restore_boot.log 2>&1 < /dev/null &
      for i in $(seq 1 30); do sleep 2; curl -s -o /dev/null -m 3 "http://127.0.0.1:4567/" && { ok "Suwayomi 就绪"; return 0; }; done
      return 1 ;;
  esac
}

# ---------- 1. 停服务 ----------
stop_svc

# ---------- 2. 快照当前状态 ----------
SNAP=""
if [ "$DO_SNAPSHOT" = 1 ]; then
  SNAP="$BK/pre-restore-$TARGET-$TS.tar.gz"
  log "快照当前状态 → $SNAP"
  if [ "$TARGET" = suwayomi ]; then
    cp -a "$ROOT/backups" "$WORK/current-backups" 2>/dev/null
    tar czf "$SNAP" -C "$ROOT" backups 2>>"$LOG" || warn "快照失败，继续"
  else
    tar czf "$SNAP" -C "$ROOT" --exclude='cache' --exclude='logs' --exclude='transcoding-temp' . 2>>"$LOG" \
      || die "快照失败，已中止（未改动任何文件）"
  fi
  [ -f "$SNAP" ] && ok "快照完成 $(du -h "$SNAP" | cut -f1)"
fi

# ---------- 3. 写入 ----------
log "写入 $ROOT"
RC=0
if [ "$TARGET" = suwayomi ]; then
  mkdir -p "$ROOT/backups"
  cp -a "$PKG" "$ROOT/backups/restored-$TS.tachibk" || RC=1
else
  if [ ${#MEMBERS[@]} -eq 0 ]; then
    tar xzf "$PKG" -C "$ROOT" --exclude='./.backupinfo.json' 2>>"$LOG" || RC=1
  else
    tar xzf "$PKG" -C "$ROOT" "${MEMBERS[@]}" 2>>"$LOG" || RC=1
  fi
fi

if [ "$RC" != 0 ]; then
  warn "写入失败"
  if [ -n "$SNAP" ] && [ "$AUTO_ROLLBACK" = 1 ]; then
    log "回滚：把快照写回 $ROOT"
    tar xzf "$SNAP" -C "$ROOT" 2>>"$LOG" && ok "已回滚"
    start_svc
  fi
  die "恢复中止"
fi
ok "文件已写入"

# ---------- 4. 启服务 ----------
if ! start_svc; then
  warn "服务启动失败（详见 /tmp/${TARGET}_restore_boot.log）"
  if [ -n "$SNAP" ] && [ "$AUTO_ROLLBACK" = 1 ]; then
    log "自动回滚中…"
    stop_svc
    tar xzf "$SNAP" -C "$ROOT" 2>>"$LOG" && ok "已回滚到恢复前状态"
    start_svc && ok "回滚后服务已恢复"
  fi
  die "恢复未完成，已回滚"
fi

# ---------- 5. 校验 ----------
echo
log "-------- 恢复后校验 --------"
if [ "$TARGET" = emby ]; then
  DB="$ROOT/data/library.db"
  [ -f "$DB" ] && {
    log "integrity_check: $(sqlite3 "$DB" 'PRAGMA integrity_check;' 2>&1 | head -1)"
    log "媒体条目: $(sqlite3 "$DB" 'select count(*) from MediaItems where type in (5,8);' 2>/dev/null)"
    log "播放记录: $(sqlite3 "$DB" 'select count(*) from UserDatas;' 2>/dev/null)"
  }
elif [ "$TARGET" = mp ]; then
  DB="$ROOT/user.db"
  [ -f "$DB" ] && {
    log "integrity_check: $(sqlite3 "$DB" 'PRAGMA integrity_check;' 2>&1 | head -1)"
    log "订阅数: $(sqlite3 "$DB" 'select count(*) from subscribe;' 2>/dev/null)"
    log "用户数: $(sqlite3 "$DB" 'select count(*) from user;' 2>/dev/null)"
  }
fi

if [ -f "$STAGE/.backupinfo.json" ]; then
  log "备份清单记录的数值：$(python3 -c "import json,sys;print(json.dumps(json.load(open(sys.argv[1])).get('stats',{}),ensure_ascii=False))" "$STAGE/.backupinfo.json" 2>/dev/null)"
fi

echo
log "==================== 完成 ===================="
[ -n "$SNAP" ] && log "恢复前快照：$SNAP（要退回就 tar xzf 它 -C $ROOT）"
log "暂存区：$STAGE"
