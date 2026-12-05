"""把探测结果写回 Emby 数据库（需先停 Emby）。

用法：
    python3 emby_apply_batch.py --dry-run    # 只看将要改什么
    python3 emby_apply_batch.py --apply      # 停 Emby → 备份 → 写库 → 启动
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime

LIBDB = "/opt/emby/programdata/data/library.db"
FIXFILE = "/tmp/mediainfo_fix.jsonl"
BACKUP_DIR = "/opt/backup"
START_SH = "/opt/emby/start.sh"
LOG = "/opt/emby-size-fix.log"


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_fix():
    rows = []
    if not os.path.exists(FIXFILE):
        return rows
    seen = set()
    with open(FIXFILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("Id") in seen:
                continue
            seen.add(d["Id"])
            rows.append(d)
    return rows


def emby_alive():
    try:
        subprocess.run(["pgrep", "-x", "EmbyServer"], check=True,
                       capture_output=True)
        return True
    except subprocess.CalledProcessError:
        return False


def wait_emby(up=True, timeout=180):
    """等待 Emby 进程状态变化。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if emby_alive() == up:
            return True
        time.sleep(2)
    return emby_alive() == up


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    rows = load_fix()
    if not rows:
        log("没有探测结果，先跑 emby_probe_batch2.py")
        return 1
    log(f"读取到 {len(rows)} 条探测结果")

    conn = sqlite3.connect(f"file:{LIBDB}?mode=ro&immutable=1", uri=True)
    cur = conn.execute(
        "select Id, Size, TotalBitrate, RunTimeTicks, Container from MediaItems "
        f"where Id in ({','.join(str(r['Id']) for r in rows)})"
    ).fetchall()
    conn.close()
    existing = {r[0]: r for r in cur}

    todo = []
    for r in rows:
        e = existing.get(r["Id"])
        if not e:
            continue
        # 已有值的不覆盖
        if e[1] and e[2]:
            continue
        todo.append(r)
    log(f"数据库中待更新 {len(todo)} 条（已有值的跳过）")

    if args.dry_run or not args.apply:
        for r in todo[:15]:
            log(f"  将要写入 {r['Id']}: Size={r['Size']} Bitrate={r['TotalBitrate']} "
                f"Ticks={r['RunTimeTicks']} Container={r['Container']}")
        if len(todo) > 15:
            log(f"  ... 其余 {len(todo) - 15} 条省略")
        log("这是预演，未修改任何数据。加 --apply 执行。")
        return 0

    # 1. 停 Emby
    log("停止 Emby ...")
    subprocess.run(["pkill", "-x", "EmbyServer"], capture_output=True)
    if not wait_emby(up=False, timeout=120):
        log("!! Emby 未能停止，中止")
        return 1
    log("Emby 已停止")

    # 2. 备份
    os.makedirs(BACKUP_DIR, exist_ok=True)
    bak = os.path.join(BACKUP_DIR,
                       f"library.db.before-batchfix-{datetime.now():%Y%m%d-%H%M%S}.db")
    shutil.copy2(LIBDB, bak)
    log(f"已备份 -> {bak}")

    # 3. 写入
    conn = sqlite3.connect(LIBDB, timeout=60)
    conn.execute("pragma busy_timeout=60000")
    ok = 0
    try:
        for r in todo:
            conn.execute(
                "update MediaItems set Size=?, TotalBitrate=?, "
                "RunTimeTicks=coalesce(?, RunTimeTicks), Container=? where Id=?",
                (r["Size"], r["TotalBitrate"], r["RunTimeTicks"],
                 r["Container"], r["Id"]),
            )
            ok += 1
        conn.commit()
        log(f"写入完成 {ok} 条")
    except sqlite3.Error as e:
        conn.rollback()
        log(f"!! 写库失败已回滚：{e}")
        conn.close()
        # 无论如何要把 Emby 拉起来
        subprocess.Popen(
            f"nohup {START_SH} > /opt/emby-boot.log 2>&1 </dev/null &",
            shell=True, start_new_session=True)
        return 1
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass

    # 4. 启动
    log("启动 Emby ...")
    subprocess.Popen(
        f"nohup {START_SH} > /opt/emby-boot.log 2>&1 </dev/null &",
        shell=True, start_new_session=True)
    for _ in range(40):
        time.sleep(3)
        try:
            import urllib.request
            urllib.request.urlopen(
                "http://127.0.0.1:8096/System/Info/Public", timeout=3)
            log("Emby 已就绪")
            break
        except Exception:  # noqa: BLE001
            continue
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
