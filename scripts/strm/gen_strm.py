#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分析：Emby 期望的 strm 路径 vs CloudSubscribe 历史记录可生成的路径"""
import sqlite3, json, os
from urllib.parse import quote
from pathlib import PurePosixPath

EMBY = os.environ.get("EMBY_DB", "/opt/emby/programdata/data/library.db")
CS   = os.environ.get("CS_DB", "/opt/mp/config/plugins/CloudSubscribe/cloudsubscribe.db")
CLOUD_ROOT = os.environ.get("CLOUD_ROOT", "/Zh")
LOCAL_ROOT = os.environ.get("LOCAL_ROOT", "/media")
BASE_URL   = os.environ.get("STRM_BASE_URL", "https://your-domain.example")

def emby_paths():
    c = sqlite3.connect("file:%s?mode=ro" % EMBY, uri=True)
    rows = c.execute(
        'select Path, Name, IndexNumber, ParentIndexNumber, SeriesName, ProductionYear '
        'from MediaItems where Path like "%.strm"').fetchall()
    c.close()
    return rows

def cloud_records():
    c = sqlite3.connect("file:%s?mode=ro" % CS, uri=True)
    rows = c.execute("select id, status, title, file_name, media_type, season, episode, payload from history_records").fetchall()
    c.close()
    out = []
    for rid, status, title, fname, mtype, season, ep, payload in rows:
        try:
            d = json.loads(payload or "{}")
        except Exception:
            d = {}
        cloud_dir = (d.get("cloud_dir") or "").strip()
        fname = (fname or d.get("file_name") or "").strip()
        if not cloud_dir or not fname:
            continue
        out.append(dict(id=rid, status=status, title=title, file_name=fname,
                        media_type=mtype, season=season, episode=ep,
                        cloud_dir=cloud_dir, year=d.get("year")))
    return out

def rel_local(cloud_dir, file_name):
    nd = "/" + cloud_dir.replace("\\", "/").strip("/")
    nr = "/" + CLOUD_ROOT.strip("/")
    if nd == nr:
        rel = ""
    elif nd.startswith(nr + "/"):
        rel = nd[len(nr):].lstrip("/")
    else:
        return None
    stem = os.path.splitext(file_name)[0]
    return (rel + "/" if rel else "") + stem + ".strm"

E = emby_paths()
print("Emby strm 条目:", len(E))
Erel = {}
for path, name, idx, pidx, series, year in E:
    assert path.startswith("/media-cloud/")
    Erel[path[len("/media-cloud/"):]] = (path, name, idx, pidx, series, year)

R = cloud_records()
print("历史记录(有 cloud_dir 的):", len(R))
G = {}
dup = 0
for r in R:
    rel = rel_local(r["cloud_dir"], r["file_name"])
    if not rel:
        continue
    if rel in G:
        dup += 1
    G[rel] = r
print("可生成路径:", len(G), " 重复覆盖:", dup)

matched = set(Erel) & set(G)
missing = set(Erel) - set(G)
extra   = set(G) - set(Erel)
print("\n命中:", len(matched))
print("Emby 需要但历史缺:", len(missing))
print("历史有但 Emby 无:", len(extra))

print("\n--- 缺失样例 20 ---")
for m in list(missing)[:20]:
    print(" MISS:", m)

print("\n--- 多余样例 10 ---")
for m in list(extra)[:10]:
    print(" EXTRA:", m, "|", G[m]["cloud_dir"])

# 按媒体类型统计缺失
from collections import Counter
cnt = Counter()
for m in missing:
    cnt[m.split("/")[0] + "/" + (m.split("/")[1] if len(m.split("/")) > 1 else "")] += 1
print("\n缺失按目录:", cnt.most_common(20))
