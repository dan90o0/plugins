#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
按 Emby 库中既有的 .strm 路径清单，从 CloudSubscribe 历史记录反推生成 strm 文件。
严格只生成 Emby 已存在的 1973 条路径，不新增任何目录，避免触发 Emby 重新识别。
内容格式遵循插件默认模板: {base_url}{file_path}
"""
import sqlite3, json, os, sys
from urllib.parse import quote

EMBY   = os.environ.get("EMBY_DB", "/opt/emby/programdata/data/library.db")
CS     = os.environ.get("CS_DB", "/opt/mp/config/plugins/CloudSubscribe/cloudsubscribe.db")
CLOUD_ROOT = os.environ.get("CLOUD_ROOT", "/Zh")      # 网盘里的根路径
LOCAL_ROOT = os.environ.get("LOCAL_ROOT", "/media")   # strm 写入的本地根
BASE_URL   = os.environ.get("STRM_BASE_URL", "https://your-domain.example")  # 播放地址前缀
EMBY_PREFIX = os.environ.get("EMBY_PREFIX", "/media-cloud/")

DRY = "--apply" not in sys.argv

def rel_local(cloud_dir, file_name):
    nd = "/" + cloud_dir.replace("\\", "/").strip("/")
    nr = CLOUD_ROOT.strip("/")
    if nd == "/" + nr:
        rel = ""
    elif nd.startswith("/" + nr + "/"):
        rel = nd[len(nr) + 2:]
    else:
        return None
    stem = os.path.splitext(file_name)[0]
    return (rel + "/" if rel else "") + stem + ".strm"

def content_for(cloud_dir, file_name):
    path = cloud_dir.rstrip("/") + "/" + file_name
    path = "/" + path.replace("\\", "/").strip("/")
    return BASE_URL + quote(path, safe="/")

# 1. Emby 期望清单
e = sqlite3.connect("file:%s?mode=ro" % EMBY, uri=True)
E = {}
for path, name in e.execute('select Path, Name from MediaItems where Path like "%.strm"'):
    E[path[len(EMBY_PREFIX):]] = name
e.close()

# 2. 历史记录索引
c = sqlite3.connect("file:%s?mode=ro" % CS, uri=True)
G = {}
for fname, payload in c.execute("select file_name, payload from history_records"):
    try:
        d = json.loads(payload or "{}")
    except Exception:
        continue
    cd = (d.get("cloud_dir") or "").strip()
    fn = (fname or d.get("file_name") or "").strip()
    if not cd or not fn:
        continue
    rel = rel_local(cd, fn)
    if not rel:
        continue
    G.setdefault(rel, (cd, fn))
c.close()

# 3. 同名目录兜底（用于 2160p/1080p 这类画质标记差异）
by_dir_stem = {}
for rel, (cd, fn) in G.items():
    d, base = os.path.split(rel)
    by_dir_stem.setdefault(d, []).append((base, cd, fn))

written = skipped = fallback = 0
missing = []
for rel, name in sorted(E.items()):
    if rel in G:
        cd, fn = G[rel]
    else:
        d, base = os.path.split(rel)
        cands = by_dir_stem.get(d) or []
        if not cands:
            missing.append(rel)
            continue
        cands.sort(key=lambda x: -len(x[0]))
        _, cd, fn = cands[0]
        fallback += 1
        print("  [兜底] %s  ->  %s" % (base, fn))

    target = os.path.join(LOCAL_ROOT, rel)
    body = content_for(cd, fn)
    if DRY:
        written += 1
        continue
    if os.path.isfile(target):
        try:
            if open(target, encoding="utf-8").read().strip() == body:
                skipped += 1
                continue
        except OSError:
            pass
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(tmp, target)
    written += 1

print("\n目标条目:", len(E))
print("本次写入:", written, "| 已存在跳过:", skipped, "| 兜底:", fallback, "| 无法解析:", len(missing))
for m in missing[:20]:
    print("  UNSOLVED:", m)
print("模式:", "DRY-RUN" if DRY else "APPLIED")
