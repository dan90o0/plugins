#!/usr/bin/env python3
"""生成备份清单 .backupinfo.json：记录版本、库清单、校验和、条目数。"""
import argparse
import datetime
import hashlib
import json
import os
import sqlite3
import sys


def sha256(path, buf=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(buf)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def query(db, sql):
    try:
        c = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        row = c.execute(sql).fetchone()
        c.close()
        return row[0] if row else None
    except Exception:
        return None


def quick_check(db):
    try:
        c = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        v = c.execute("PRAGMA quick_check").fetchone()
        c.close()
        return v[0] if v else "unknown"
    except Exception as e:
        return "error: %s" % e


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--snap", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--app-version", default="")
    ap.add_argument("--mode", default="snapshot")
    ap.add_argument("--skipped", default="")
    aa = ap.parse_args()

    dbs = []
    for dp, dn, fn in os.walk(aa.snap):
        for f in sorted(fn):
            if not f.endswith(".db"):
                continue
            p = os.path.join(dp, f)
            rel = os.path.relpath(p, aa.snap)
            dbs.append({
                "path": rel,
                "size": os.path.getsize(p),
                "sha256": sha256(p),
                "integrity": quick_check(p),
            })

    stats = {}
    base = aa.snap
    if aa.target == "emby":
        stats["media_items"] = query(os.path.join(base, "data/library.db"),
                                     "select count(*) from MediaItems where type in (5,8)")
        stats["users"] = query(os.path.join(base, "data/users.db"),
                               "select count(*) from LocalUsersv2")
        stats["playback_entries"] = query(os.path.join(base, "data/library.db"),
                                          "select count(*) from UserDatas")
    else:
        stats["subscriptions"] = query(os.path.join(base, "user.db"),
                                       "select count(*) from subscribe")
        stats["users"] = query(os.path.join(base, "user.db"),
                               "select count(*) from user")
        stats["plugin_data"] = query(os.path.join(base, "user.db"),
                                     "select count(*) from plugindata")

    info = {
        "schema": 1,
        "target": aa.target,
        "mode": aa.mode,
        "created_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "app_version": aa.app_version,
        "host": os.uname().nodename,
        "source_root": aa.source,
        "stats": stats,
        "databases": dbs,
        "skipped_zero_byte": [x for x in aa.skipped.split(",") if x],
    }
    with open(aa.out, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    main()
